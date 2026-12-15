"""Routines the scheduler skipped because their config is invalid.

One invalid routine must not stop the others, but it must not vanish either:
a tick that skips it writes why here (`state/invalid-routines.json`), and the
inbox Health view and NEEDS YOU read it. The file is the whole truth as of the
latest tick that checked (every tick validates every enabled routine), so a
routine that became valid again drops out on the next tick.

    {"routines": {"<id>": {"problems": ["..."], "hint": "...",
                           "since": "2026-12-14T17:35:00Z"}}}

`since` is when the routine was first seen invalid in this run of ticks, and
is kept while it stays invalid. A global config error (nothing can be
loaded: the tick fails) is kept as a top-level `"global"` text until a tick
loads the routines again. A dry run writes nothing.
"""
import json
import re
from pathlib import Path

from . import state
from .shell import utc_now_iso

FILE = "invalid-routines.json"


def path(base_dir):
    return Path(base_dir) / "state" / FILE


def _load(base_dir):
    try:
        data = json.loads(path(base_dir).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read(base_dir):
    """`{routine id: {"problems": [...], "hint": str, "since": str}}`; {} when
    there is no file or it cannot be read (a read never raises)."""
    routines = _load(base_dir).get("routines")
    if not isinstance(routines, dict):
        return {}
    out = {}
    for rid, entry in routines.items():
        if not isinstance(rid, str) or not isinstance(entry, dict):
            continue
        problems = entry.get("problems")
        if not isinstance(problems, list):
            continue
        problems = [p for p in problems if isinstance(p, str) and p]
        if not problems:
            continue
        hint = entry.get("hint")
        since = entry.get("since")
        out[rid] = {"problems": problems,
                    "hint": hint if isinstance(hint, str) else "",
                    "since": since if isinstance(since, str) else "",
                    "holds_all": entry.get("holds_all") is True}
    return out


def read_global(base_dir):
    """The global config error the last failed tick recorded, or ''."""
    text = _load(base_dir).get("global")
    return text if isinstance(text, str) else ""


def skipped(base_dir, routines):
    """The recorded entries that still apply to `routines`: the routine is
    there and enabled (a deleted or disabled routine's record is stale)."""
    by_id = {r.get("id"): r for r in routines if isinstance(r, dict)}
    return {rid: entry for rid, entry in read(base_dir).items()
            if rid in by_id and by_id[rid].get("enabled", True)}


def lines(skipped_entries):
    """`<id> is not running: <reason>` for each entry, in id order."""
    return [f"{rid} is not running: {full_reason(rid, entry)}"
            for rid, entry in sorted(skipped_entries.items())]


def entries(base_dir, found, hints=None, now_iso=None, holds_all=()):
    """The entries for `found` (`{id: [problem, ...]}`): `since` is kept for
    a routine already recorded, else now. `holds_all` names the routines whose
    barrier covers every source kind. Pure: nothing is written."""
    hints = hints or {}
    before = read(base_dir)
    stamp = now_iso or utc_now_iso()
    return {rid: {"problems": list(problems), "hint": hints.get(rid, ""),
                  "since": (before.get(rid) or {}).get("since") or stamp,
                  "holds_all": rid in holds_all}
            for rid, problems in found.items()}


def _write(base_dir, routines, global_error):
    target = path(base_dir)
    if not routines and not global_error and not target.exists():
        return False
    data = {"routines": routines}
    if global_error:
        data["global"] = global_error
    state.ensure_private_dir(target.parent)
    state.write_atomic(target, json.dumps(data, sort_keys=True), mode=0o600)
    return True


def record(base_dir, found, hints=None, now_iso=None, new_entries=None):
    """Replace the file's routines with `found` (see `entries`, or pass its
    result as `new_entries`) and clear any global error, which a tick that
    got this far proves gone. Writes only when something changed and creates
    nothing when there is nothing to record. Returns True when it wrote.
    Raises OSError on a failed write: the caller decides."""
    after = new_entries if new_entries is not None else entries(
        base_dir, found, hints, now_iso)
    if after == read(base_dir) and not read_global(base_dir):
        return False
    return _write(base_dir, after, "")


def set_global(base_dir, text):
    """Record a global config error (nothing can run: see `daemon._tick_routines`),
    keeping the recorded routines. A later good tick clears it."""
    text = re.sub(r"\s+", " ", str(text)).strip()[:500]
    if text == read_global(base_dir):
        return False
    return _write(base_dir, read(base_dir), text)


HOLDS_ALL_TEXT = "holds back capture of every source until fixed"


def full_reason(rid, entry):
    """The reason, plus a note when this routine's barrier covers every
    source kind (so it holds back all capture, not just its own)."""
    text = reason(rid, entry["problems"])
    if entry.get("holds_all"):
        text += f" ({HOLDS_ALL_TEXT})"
    return text


def reason(rid, problems):
    """The problems as one line: the routine's own `<id>: ` prefix dropped,
    several joined by `; `."""
    lead = f"{rid}: "
    parts = [p[len(lead):] if p.startswith(lead) else p for p in problems]
    return re.sub(r"\s+", " ", "; ".join(parts)).strip()
