"""Routines the scheduler skipped because their config is invalid.

One invalid routine must not stop the others, but it must not vanish either:
a tick that skips it writes why here (`state/invalid-routines.json`), and the
inbox Health view and NEEDS YOU read it. The file is the whole truth as of the
latest tick that checked (every tick validates every enabled routine), so a
routine that became valid again drops out on the next tick.

    {"routines": {"<id>": {"problems": ["..."], "hint": "...",
                           "since": "2026-12-14T17:35:00Z"}}}

`since` is when the routine was first seen invalid in this run of ticks, and
is kept while it stays invalid. A dry run writes nothing.
"""
import json
import re
from pathlib import Path

from . import state
from .shell import utc_now_iso

FILE = "invalid-routines.json"


def path(base_dir):
    return Path(base_dir) / "state" / FILE


def read(base_dir):
    """`{routine id: {"problems": [...], "hint": str, "since": str}}`; {} when
    there is no file or it cannot be read (a read never raises)."""
    try:
        data = json.loads(path(base_dir).read_text())
    except (OSError, ValueError):
        return {}
    routines = data.get("routines") if isinstance(data, dict) else None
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
                    "since": since if isinstance(since, str) else ""}
    return out


def record(base_dir, found, hints=None, now_iso=None):
    """Replace the file's content with `found` (`{id: [problem, ...]}`),
    keeping `since` of the routines that were already there. Writes only when
    something changed, and creates nothing when there is nothing to record.
    Returns True when it wrote. Raises OSError on a failed write: the caller
    decides (the tick logs it and goes on)."""
    hints = hints or {}
    before = read(base_dir)
    stamp = now_iso or utc_now_iso()
    after = {}
    for rid, problems in found.items():
        since = (before.get(rid) or {}).get("since") or stamp
        after[rid] = {"problems": list(problems),
                      "hint": hints.get(rid, ""), "since": since}
    if after == before:
        return False
    target = path(base_dir)
    if not after and not target.exists():
        return False
    state.ensure_private_dir(target.parent)
    state.write_atomic(
        target, json.dumps({"routines": after}, sort_keys=True), mode=0o600)
    return True


def reason(rid, problems):
    """The problems as one line: the routine's own `<id>: ` prefix dropped,
    several joined by `; `."""
    lead = f"{rid}: "
    parts = [p[len(lead):] if p.startswith(lead) else p for p in problems]
    return re.sub(r"\s+", " ", "; ".join(parts)).strip()
