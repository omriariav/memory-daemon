"""Maintenance kind `github`: watch listed GitHub PRs, issues and releases with `gh`.

Deterministic and model-free. Each run reads every watched item with
`gh pr view` / `gh issue view`; when someone other than the owner added a
comment or review, or the state or review decision changed, ONE event per item
goes to state/events.jsonl (source `github`), which the inbox shows as a row.
The first run of an item records a baseline and emits nothing.

A `{repo, releases: stable|all}` entry watches the repo's published releases
(`gh release list`, drafts left out): each run, the tags that pass the filter
and were not announced before go out as ONE event. `stable` keeps only tags that are a plain
version (`v1.2.3`, `1.2`): no pre-release flag and no suffix such as
`-rc.1` or `-git46bd25.0`, which some repos publish for every branch build
without marking them pre-release. `all` keeps every published release. The
`notify_on` and `ignore` settings do not apply to releases.

State (`state/github-watch/<routine id>.json`, mode 0600):

    {"v": 1, "items": {"owner/repo#pr66": {
        "seen": [comment and review ids], "state": "OPEN",
        "decision": "", "done": false}}}

A failed read (no gh, not logged in, network, non-zero exit, odd output) leaves
that item's state alone and emits nothing for it; the run then raises after
the other items were handled, so the daemon's normal failure accounting and
alert streaks see it. Bodies and titles are untrusted text: they are cut to a
plain one-line excerpt and never interpreted.
"""
import hashlib
import json
import os
import re
import secrets
import subprocess
import time
import urllib.parse
from pathlib import Path

from . import events as event_stream
from . import shell, state
from .chat_text import redact_secrets
from .shell import log

KIND = "github"
SOURCE = "github"
NOTIFY_VALUES = ("comment", "review", "state")
MAX_WATCH = 30
GH_TIMEOUT_S = 60
RUN_DEADLINE_S = 120       # all items of one run together
HOST = "github.com"
# `gh --json` gives GraphQL logins, which carry no `[bot]` suffix.
DEFAULT_IGNORE = ("github-actions", "dependabot", "codecov")
EXCERPT_CHARS = 200
MAX_ACTIVITY = 10          # activity lines kept in one event
TITLE_MAX = 300
TERMINAL = ("MERGED", "CLOSED")
RELEASE_MODES = ("stable", "all")
RELEASE_LIMIT = 300        # newest releases read per run (gh pages)
KNOWN_MAX = 500            # announced tags kept in state
TAG_MAX = 128
STABLE_TAG_RE = re.compile(r"^v?[0-9]+(\.[0-9]+){1,3}$")
RELEASE_FIELDS = "tagName,name,isPrerelease,isDraft,publishedAt,createdAt"
REPO_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.\.?$)[A-Za-z0-9_.][A-Za-z0-9_.-]{0,99}$"
)
LOGIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")
IGNORE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}(\[bot\])?$")
PR_FIELDS = "state,reviewDecision,reviews,comments,mergedAt,closedAt,url,title"
ISSUE_FIELDS = "state,comments,closedAt,url,title"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


# Replaced by tests: the one clock the per-run deadline reads.
_clock = time.monotonic


class WatchFailure(RuntimeError):
    """One item could not be read; its state must stay as it was."""


class DeadlineExceeded(WatchFailure):
    """The run's time was used up before this item was read."""


def _is_posint(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def notify_on(cfg):
    return list(cfg.get("notify_on", NOTIFY_VALUES))


def ignore_list(cfg):
    return [str(x).lower() for x in cfg.get("ignore", DEFAULT_IGNORE)]


def item_key(entry):
    """`owner/repo#pr66` / `owner/repo#issue65` / `owner/repo#releases`: the
    state key of one entry."""
    if "pr" in entry:
        return f"{entry['repo']}#pr{entry['pr']}"
    if "releases" in entry:
        return f"{entry['repo']}#releases"
    return f"{entry['repo']}#issue{entry['issue']}"


def config_problems(rid, cfg):
    """Validation problems for a `maintenance` block of this kind."""
    problems = []
    watch = cfg.get("watch")
    if not isinstance(watch, list) or not watch:
        problems.append(
            f"{rid}: maintenance.watch must be a non-empty list of "
            "{repo: owner/name, pr: N}, {repo: owner/name, issue: N} or "
            "{repo: owner/name, releases: stable|all}"
        )
        watch = []
    elif len(watch) > MAX_WATCH:
        problems.append(
            f"{rid}: maintenance.watch lists {len(watch)} items; at most "
            f"{MAX_WATCH}"
        )
    seen = set()
    for index, entry in enumerate(watch):
        label = f"{rid}: maintenance.watch[{index}]"
        if not isinstance(entry, dict):
            problems.append(f"{label} must be a mapping")
            continue
        unknown = set(entry) - {"repo", "pr", "issue", "releases"}
        if unknown:
            problems.append(
                f"{label} has unknown key(s) "
                f"{', '.join(sorted(map(str, unknown)))}"
            )
        repo = entry.get("repo")
        if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
            problems.append(f"{label}.repo must look like owner/name")
        kinds = [k for k in ("pr", "issue", "releases") if k in entry]
        if len(kinds) != 1:
            problems.append(
                f"{label} needs exactly one of pr, issue or releases")
            continue
        if kinds[0] == "releases":
            if entry["releases"] not in RELEASE_MODES:
                problems.append(
                    f"{label}.releases must be one of "
                    f"{', '.join(RELEASE_MODES)}")
                continue
        elif not _is_posint(entry[kinds[0]]):
            problems.append(f"{label}.{kinds[0]} must be a positive integer")
            continue
        if isinstance(repo, str):
            key = item_key(entry).lower()
            if key in seen:
                problems.append(f"{label} repeats {item_key(entry)}")
            seen.add(key)
    owner = cfg.get("self")
    if not isinstance(owner, str) or not LOGIN_RE.fullmatch(owner):
        problems.append(
            f"{rid}: maintenance.self is required: your GitHub login, whose "
            "own activity is ignored"
        )
    if "notify_on" in cfg:
        value = cfg["notify_on"]
        if (
            not isinstance(value, list) or not value
            or any(v not in NOTIFY_VALUES for v in value)
            or len(set(value)) != len(value)
        ):
            problems.append(
                f"{rid}: maintenance.notify_on must be a non-empty list of "
                f"{', '.join(NOTIFY_VALUES)}"
            )
    if "account" in cfg and (
        not isinstance(cfg["account"], str)
        or not LOGIN_RE.fullmatch(cfg["account"])
    ):
        problems.append(
            f"{rid}: maintenance.account must be a GitHub login (the gh "
            "account to read with)"
        )
    if "ignore" in cfg:
        value = cfg["ignore"]
        if not isinstance(value, list) or any(
            not isinstance(v, str) or not IGNORE_RE.fullmatch(v)
            for v in value
        ):
            problems.append(
                f"{rid}: maintenance.ignore must be a list of GitHub logins "
                "(bots and apps whose activity never notifies)"
            )
    return problems


# --- state ------------------------------------------------------------------

def state_path(base_dir, routine_id):
    return Path(base_dir) / "state" / "github-watch" / f"{routine_id}.json"


def new_epoch():
    return secrets.token_hex(6)


def load_state(path):
    """(epoch, items, cursor). A missing or damaged file gives a new epoch and no
    items: everything is baselined again, nothing is backfilled. The epoch is
    mixed into every event id, so a reset state cannot reproduce the id of an
    event written before it. `cursor` is where the next run starts in the watch
    list (see `run`)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return new_epoch(), {}, 0
    except (OSError, ValueError) as exc:
        log(f"github_watch WARN state unreadable ({type(exc).__name__}); "
            "items are baselined again, nothing is backfilled")
        return new_epoch(), {}, 0
    if not isinstance(data, dict):
        return new_epoch(), {}, 0
    epoch = data.get("epoch")
    if not isinstance(epoch, str) or not re.fullmatch(r"[0-9a-f]{12}", epoch):
        epoch = new_epoch()
    cursor = data.get("cursor")
    if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < 0:
        cursor = 0
    items = data.get("items")
    if not isinstance(items, dict):
        return epoch, {}, cursor
    return epoch, {k: v for k, v in items.items() if isinstance(v, dict)}, \
        cursor


def save_state(path, epoch, items, cursor=0):
    state.ensure_private_dir(path.parent)
    state.write_atomic(
        path,
        json.dumps({"v": 1, "epoch": epoch, "cursor": cursor, "items": items},
                   ensure_ascii=False, sort_keys=True, allow_nan=False)
        + "\n",
        mode=0o600,
    )


# --- reading gh -------------------------------------------------------------

def _tail(text, chars=300):
    return redact_secrets(" ".join(str(text).split()))[-chars:]


def _gh(argv, token=None, timeout=GH_TIMEOUT_S):
    """Run `gh` and return stdout. Raises WatchFailure on any problem.

    The one place that starts a process, so tests replace it. The child gets
    PATH and HOME only, on github.com, so an inherited GH_TOKEN, GH_HOST or
    GH_CONFIG_DIR cannot pick another account; `token` (GH_TOKEN) is set only
    for the calls that pass it.
    """
    binary = shell.optional_bin("gh", "WORKSPACE_DAEMON_GH_BIN")
    if binary is None:
        raise WatchFailure(
            "gh not found (install the GitHub CLI or set "
            "WORKSPACE_DAEMON_GH_BIN)")
    env = {"PATH": os.environ.get("PATH", ""),
           "HOME": os.environ.get("HOME", ""),
           "GH_HOST": HOST, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1",
           "GH_NO_UPDATE_NOTIFIER": "1"}
    if token:
        env["GH_TOKEN"] = token
    try:
        proc = subprocess.run(
            [binary, *argv], stdin=subprocess.DEVNULL, capture_output=True,
            text=True, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired:
        raise WatchFailure(f"gh timed out after {timeout:g}s") from None
    except OSError as exc:
        raise WatchFailure(f"cannot start gh: {exc}") from None
    if proc.returncode != 0:
        raise WatchFailure(
            f"gh exited {proc.returncode}: {_tail(proc.stderr)}")
    return proc.stdout


def _budget(remaining):
    """Seconds one gh call may take: at most GH_TIMEOUT_S and at most what
    is left of the run. Raises DeadlineExceeded when less than a second is."""
    left = remaining()
    if left < 1:
        raise DeadlineExceeded(
            f"not reached within the {RUN_DEADLINE_S}s run limit")
    return min(GH_TIMEOUT_S, left)


def account_token(account, remaining):
    """The token of the named gh account, checked to belong to it.

    `remaining()` gives the seconds left of the run; it is read again before
    each of the two gh calls, which are capped to it. Raises WatchFailure when
    gh has no such account, the token answers as another login, or the time
    is used up (fail closed: no token is used unchecked). The token is never
    logged.
    """
    token = _gh(["auth", "token", "--hostname", HOST, "--user", account],
                timeout=_budget(remaining)).strip()
    if not token:
        raise WatchFailure(f"gh has no token for account {account}")
    login = _gh(["api", "user", "--jq", ".login"], token=token,
                timeout=_budget(remaining)).strip()
    if login.lower() != account.lower():
        raise WatchFailure(
            f"token for account {account} belongs to {_line(login, 64)!r}")
    return token


def fetch(entry, token=None, timeout=GH_TIMEOUT_S):
    """The raw gh JSON of one watched item (a dict)."""
    if "pr" in entry:
        argv = ["pr", "view", str(entry["pr"]), "-R", entry["repo"],
                "--json", PR_FIELDS]
    else:
        argv = ["issue", "view", str(entry["issue"]), "-R", entry["repo"],
                "--json", ISSUE_FIELDS]
    out = _gh(argv, token=token, timeout=timeout)
    try:
        data = json.loads(out)
    except ValueError:
        raise WatchFailure(
            f"gh output is not JSON: {_tail(out, 120)}") from None
    if not isinstance(data, dict):
        raise WatchFailure("gh output is not a JSON object")
    return data


def fetch_releases(entry, token=None, timeout=GH_TIMEOUT_S):
    """The raw gh JSON of the repo's newest RELEASE_LIMIT releases (a list,
    newest created first; gh pages for us), drafts left out."""
    out = _gh(["release", "list", "-R", entry["repo"], "--exclude-drafts",
               "--limit", str(RELEASE_LIMIT), "--json", RELEASE_FIELDS],
              token=token, timeout=timeout)
    try:
        data = json.loads(out)
    except ValueError:
        raise WatchFailure(
            f"gh output is not JSON: {_tail(out, 120)}") from None
    if not isinstance(data, list):
        raise WatchFailure("gh output is not a JSON list")
    return data


def _iso(value):
    return value if isinstance(value, str) else ""


def observe_releases(data, routine_id=None):
    """Normalize gh release JSON: [{tag, name, at, created, prerelease}].
    Raises WatchFailure when a row is not an object. A row whose tag is not
    plain one-line text (too long, control or bidi characters) is skipped with
    a warning, so one odd tag cannot fail the entry on every run."""
    rows = []
    for row in data:
        if not isinstance(row, dict):
            raise WatchFailure("gh output: a release row is not an object")
        if row.get("isDraft") is True:
            continue
        tag = row.get("tagName")
        if not isinstance(tag, str) or not tag or len(tag) > TAG_MAX \
                or _line(tag, TAG_MAX) != tag:
            log(f"routine={routine_id} maintenance={KIND} WARN a release "
                "with an odd tag skipped")
            continue
        rows.append({
            "tag": tag, "name": _line(row.get("name"), 200),
            "at": _iso(row.get("publishedAt")),
            "created": _iso(row.get("createdAt")),
            "prerelease": row.get("isPrerelease") is True,
        })
    return rows


def release_wanted(row, mode):
    if mode == "all":
        return True
    return not row["prerelease"] and bool(STABLE_TAG_RE.fullmatch(row["tag"]))


def evaluate_releases(prev, rows, mode):
    """(new_state, activity, baseline) for a releases entry.

    `known` lists the tags that passed the filter and were announced (or were
    there at the baseline), oldest first, capped at KNOWN_MAX: a release is
    news when it passes the filter now and is not known. So a pre-release
    whose flag is later removed is announced then, and a stable tag that
    leaves the newest RELEASE_LIMIT and comes back is not announced twice.
    `newest` is the newest createdAt of the read: when the next read does not
    reach back to it, releases in between may have been missed (`gap`)."""
    wanted = [r for r in rows if release_wanted(r, mode)]
    created = [r["created"] for r in rows if r["created"]]
    newest = max(created) if created else ""
    if prev is None:
        known = [r["tag"] for r in reversed(wanted)][-KNOWN_MAX:]
        return {"known": known, "newest": newest, "done": False}, [], True
    known = [t for t in (prev.get("known") or []) if isinstance(t, str)]
    known_set = set(known)
    fresh = [r for r in wanted if r["tag"] not in known_set]
    activity = [{"who": "", "what": f"released {r['tag']}", "at": r["at"],
                 "excerpt": r["name"] if r["name"] != r["tag"] else "",
                 "id": f"release:{r['tag']}", "tag": r["tag"]}
                for r in fresh]
    activity.sort(key=lambda a: a["at"], reverse=True)
    prev_newest = prev.get("newest") if isinstance(prev.get("newest"), str) \
        else ""
    full = len(rows) >= RELEASE_LIMIT
    gap = full and (not prev_newest
                    or (created and min(created) > prev_newest))
    known = (known + [r["tag"] for r in reversed(fresh)])[-KNOWN_MAX:]
    new = {"known": known, "newest": newest or prev_newest, "done": False,
           "n": int(prev.get("n") or 0) + (1 if activity else 0),
           "gap": bool(gap)}
    return new, activity, False


def build_release_event(routine_id, entry, activity, seq, epoch):
    repo = entry["repo"]
    digest = hashlib.sha256(
        (f"{epoch}|{seq}|" + "|".join(sorted(a["id"] for a in activity))
         ).encode()
    ).hexdigest()[:12]
    # The tag is untrusted: percent-encode it, so `#`, `?` or `%2e%2e` cannot
    # change which github.com page the link opens.
    tag = urllib.parse.quote(activity[0]["tag"], safe="/")
    title = _line(f"{repo} releases: {summarize(activity)}", TITLE_MAX)
    lines = [{"who": a["who"], "what": a["what"], "at": a["at"],
              "excerpt": a["excerpt"]} for a in activity[:MAX_ACTIVITY]]
    details = {
        "untrusted": True, "repo": repo, "number": None, "type": "releases",
        "title": f"{repo} releases",
        "url": f"https://github.com/{repo}/releases/tag/{tag}",
        "state": "", "final": False, "activity": lines,
    }
    if len(activity) > MAX_ACTIVITY:
        details["more"] = len(activity) - MAX_ACTIVITY
    return event_stream.build(
        routine_id, "activity", None,
        f"{SOURCE}:{repo}#releases:{digest}", title, [],
        details=details, stable=digest)


def _line(value, limit):
    """Plain one-line text of at most `limit` characters."""
    if not isinstance(value, str):
        return ""
    text = " ".join(_CONTROL.sub(" ", value).split())
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return text


def _login(node):
    author = node.get("author") if isinstance(node, dict) else None
    login = author.get("login") if isinstance(author, dict) else None
    return _line(login, 64) or "ghost"


def observe(data):
    """Normalize gh JSON: {state, decision, title, url, comments, reviews}.

    Raises WatchFailure when the shape is not what gh is documented to give.
    """
    state_value = data.get("state")
    if not isinstance(state_value, str) or not state_value:
        raise WatchFailure("gh output has no state")
    comments, reviews = [], []
    for key, store, when, extra in (
            ("comments", comments, "createdAt", False),
            ("reviews", reviews, "submittedAt", True)):
        rows = data.get(key, [])
        if rows is None:
            rows = []
        if not isinstance(rows, list):
            raise WatchFailure(f"gh output: {key} is not a list")
        for row in rows:
            if not isinstance(row, dict):
                raise WatchFailure(f"gh output: a {key} row is not an object")
            rid = row.get("id")
            if not isinstance(rid, str) or not rid:
                raise WatchFailure(f"gh output: a {key} row has no id")
            entry = {
                "id": rid, "who": _login(row),
                "at": row.get(when) if isinstance(row.get(when), str) else "",
                "body": row.get("body") if isinstance(row.get("body"), str)
                else "",
            }
            if extra:
                entry["state"] = _line(row.get("state"), 32)
            store.append(entry)
    decision = data.get("reviewDecision")
    if not _line(state_value, 32):
        raise WatchFailure("gh output has no state")
    return {
        "state": _line(state_value, 32).upper(),
        "decision": _line(decision, 32) if isinstance(decision, str) else "",
        "title": _line(data.get("title"), 200),
        "url": data.get("url") if isinstance(data.get("url"), str) else "",
        "comments": comments, "reviews": reviews,
    }


# --- the decision -----------------------------------------------------------

def ignorable(login, owner, ignore=DEFAULT_IGNORE):
    """Own activity, bots and the `ignore` logins never notify."""
    low = login.lower()
    bare = low[:-5] if low.endswith("[bot]") else low
    return (low == owner.lower() or low.endswith("[bot]")
            or low in ignore or bare in ignore)


def evaluate(prev, obs, owner, notify, ignore=DEFAULT_IGNORE):
    """Compare one observation with the saved state of the item.

    Returns (new_state, activity, baseline). `activity` is a list of
    {"who", "what", "at", "excerpt", "id"} ordered by time; empty means
    nothing to report. `baseline` is True on the first sight of the item.
    """
    ids = {c["id"] for c in obs["comments"]} | {r["id"] for r in obs["reviews"]}
    if prev is None:
        return ({"seen": sorted(ids), "state": obs["state"],
                 "decision": obs["decision"],
                 "done": obs["state"] in TERMINAL}, [], True)
    seen = set(prev.get("seen") or [])
    activity = []
    if "comment" in notify:
        for c in obs["comments"]:
            if c["id"] not in seen and not ignorable(c["who"], owner, ignore):
                activity.append({
                    "who": c["who"], "what": "commented", "at": c["at"],
                    "excerpt": _excerpt(c["body"]), "id": c["id"]})
    new_reviews = [r for r in obs["reviews"] if r["id"] not in seen
                   and not ignorable(r["who"], owner, ignore)]
    if "review" in notify:
        for r in new_reviews:
            activity.append({
                "who": r["who"],
                "what": "reviewed: " + (r.get("state") or "COMMENTED"),
                "at": r["at"], "excerpt": _excerpt(r["body"]), "id": r["id"]})
    activity.sort(key=lambda a: a["at"])
    terminal = obs["state"] in TERMINAL
    if "state" in notify:
        old_state = str(prev.get("state") or "")
        if obs["state"] != old_state:
            word = {"MERGED": "merged", "CLOSED": "closed",
                    "OPEN": "reopened"}.get(obs["state"],
                                            obs["state"].lower())
            activity.append({"who": "", "what": word, "at": "",
                             "excerpt": "", "id": f"state:{obs['state']}"})
        old_decision = str(prev.get("decision") or "")
        # A decision that moved because of your own review (or a bot's) is
        # not news: report it only with a new review by someone else.
        if obs["decision"] != old_decision and new_reviews:
            activity.append({
                "who": "",
                "what": "review decision "
                        f"{old_decision or 'none'} -> {obs['decision'] or 'none'}",
                "at": "", "excerpt": "",
                "id": f"decision:{obs['decision']}"})
    new = {"seen": sorted(seen | ids), "state": obs["state"],
           "decision": obs["decision"], "done": terminal,
           # Counts reported batches: it keeps two identical-looking ones
           # (a decision that flips back and forth) apart.
           "n": int(prev.get("n") or 0) + (1 if activity else 0)}
    return new, activity, False


def _excerpt(body):
    """A plain one-line excerpt. Secrets are redacted before the cut, so a
    token that straddles the limit is not left half visible."""
    return _line(redact_secrets(body), EXCERPT_CHARS)


def summarize(activity):
    """`alice reviewed: CHANGES_REQUESTED; bob commented (2); merged`."""
    parts, counts = [], {}
    for a in activity:
        key = (a["who"], a["what"])
        counts[key] = counts.get(key, 0) + 1
    shown = set()
    for a in activity:
        key = (a["who"], a["what"])
        if key in shown:
            continue
        shown.add(key)
        text = f"{a['who']} {a['what']}".strip()
        if counts[key] > 1:
            text += f" ({counts[key]})"
        parts.append(text)
    return "; ".join(parts)


def build_event(routine_id, entry, obs, activity, final, seq, epoch):
    repo = entry["repo"]
    kind = "pr" if "pr" in entry else "issue"
    number = entry.get("pr") or entry.get("issue")
    digest = hashlib.sha256(
        (f"{epoch}|{seq}|" + "|".join(sorted(a["id"] for a in activity))
         ).encode()
    ).hexdigest()[:12]
    summary = summarize(activity)
    if final:
        summary += " - done, polling stopped; remove it from the routine YAML"
    title = _line(f"{repo}#{number}: {summary} - {obs['title']}", TITLE_MAX)
    lines = [{"who": a["who"], "what": a["what"], "at": a["at"],
              "excerpt": a["excerpt"]} for a in activity[:MAX_ACTIVITY]]
    details = {
        "untrusted": True, "repo": repo, "number": number, "type": kind,
        "title": obs["title"], "url": obs["url"], "state": obs["state"],
        "final": bool(final), "activity": lines,
    }
    if len(activity) > MAX_ACTIVITY:
        details["more"] = len(activity) - MAX_ACTIVITY
    # `stable` makes the id time-independent: if the state write fails after
    # an emit, the repeat has the same id and readers drop it.
    return event_stream.build(
        routine_id, "activity", None,
        f"{SOURCE}:{repo}#{kind}{number}:{digest}", title, [],
        details=details, stable=digest)


# --- the run ----------------------------------------------------------------

def run(cfg, base_dir, dry_run=False, routine_id=None):
    """Read every watched item and emit what is new. Raises RuntimeError at
    the end when any item could not be read (the others were handled).

    The whole run has RUN_DEADLINE_S: items not reached in time count as
    failures and keep their state. The run starts at the `cursor` saved in the
    state and walks the list round; the next run starts at the first item this
    one did not reach (or at the top when it reached them all), so the same
    tail items do not always time out.
    """
    started = _clock()
    owner = cfg["self"]
    notify = notify_on(cfg)
    ignore = ignore_list(cfg)
    account = cfg.get("account") or owner
    path = state_path(base_dir, routine_id)
    epoch, items, cursor = load_state(path)
    watch = cfg["watch"]
    wanted = {item_key(e) for e in watch}
    items = {k: v for k, v in items.items() if k in wanted}
    start = cursor % len(watch)
    order = [(i, watch[i]) for i in
             list(range(start, len(watch))) + list(range(start))]
    report = {"items": len(watch), "emitted": 0, "baselined": 0,
              "skipped_done": 0, "failed": 0, "dry_run": dry_run}
    failures = []
    token, token_error = None, None
    first_unreached = None

    def remaining():
        return RUN_DEADLINE_S - (_clock() - started)

    for index, entry in order:
        key = item_key(entry)
        prev = items.get(key)
        if prev is not None and prev.get("done"):
            report["skipped_done"] += 1
            continue
        try:
            if remaining() < 1:
                raise DeadlineExceeded(
                    f"not reached within the {RUN_DEADLINE_S}s run limit")
            if token is None and token_error is None:
                try:
                    token = account_token(account, remaining)
                except DeadlineExceeded:
                    raise
                except WatchFailure as exc:
                    token_error = str(exc)
            if token_error:
                raise WatchFailure(f"account {account}: {token_error}")
            if "releases" in entry:
                obs = observe_releases(fetch_releases(
                    entry, token=token, timeout=_budget(remaining)),
                    routine_id)
            else:
                obs = observe(fetch(entry, token=token,
                                    timeout=_budget(remaining)))
        except WatchFailure as exc:
            if isinstance(exc, DeadlineExceeded) and first_unreached is None:
                first_unreached = index
            report["failed"] += 1
            failures.append(f"{key}: {exc}")
            log(f"routine={routine_id} maintenance={KIND} WARN {key}: {exc}; "
                "state unchanged")
            continue
        if "releases" in entry:
            new, activity, baseline = evaluate_releases(
                prev, obs, entry["releases"])
            if new.get("gap"):
                log(f"routine={routine_id} maintenance={KIND} WARN {key}: "
                    f"the {len(obs)} newest releases do not reach back to the "
                    "last read; releases in between may have been missed "
                    "(poll more often)")
        else:
            new, activity, baseline = evaluate(
                prev, obs, owner, notify, ignore)
        if baseline:
            report["baselined"] += 1
            note = " (already finished: not polled again)" if new["done"] \
                else ""
            log(f"routine={routine_id} maintenance={KIND} {key} baseline "
                f"recorded{note}" + (" [dry run: not saved]" if dry_run else ""))
        elif activity:
            event = build_release_event(
                routine_id, entry, activity, new["n"], epoch) \
                if "releases" in entry else build_event(
                    routine_id, entry, obs, activity, new["done"], new["n"],
                    epoch)
            if dry_run:
                log(f"routine={routine_id} maintenance={KIND} would emit "
                    + json.dumps(event, ensure_ascii=False, sort_keys=True))
                continue
            if not event_stream.emit(base_dir, event):
                report["failed"] += 1
                failures.append(f"{key}: event not written")
                continue      # state stays, so the next run retries
            report["emitted"] += 1
        elif new["done"] and not (prev or {}).get("done"):
            log(f"routine={routine_id} maintenance={KIND} {key} finished "
                f"({obs['state']}); notify_on has no `state`, so no item; "
                "polling stopped")
        if dry_run:
            continue
        items[key] = new
        try:
            save_state(path, epoch, items, cursor)
        except OSError as exc:
            failures.append(f"{key}: state not saved: {exc}")
            report["failed"] += 1
            break
    next_cursor = 0 if first_unreached is None else first_unreached
    if not dry_run and next_cursor != cursor:
        try:
            save_state(path, epoch, items, next_cursor)
        except OSError as exc:
            failures.append(f"cursor not saved: {exc}")
    if failures:
        raise RuntimeError(
            f"github watch: {len(failures)} problem(s): "
            + "; ".join(failures[:5]))
    return report
