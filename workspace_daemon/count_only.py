"""`run --count-only`: list what a run would process, change nothing.

The runner lists and routes candidates against a read-only ledger and cursor
store, then hands the owned claims here instead of fetching or analysing
them. Output is counts and an estimate only; no item text is printed.
"""
from pathlib import Path

from . import gmail_mcp, slack_mcp
from .shell import log


def _is_new(processed, item_id):
    """New, changed, or a failed sink that the next run would retry."""
    entry = processed.get(item_id)
    return (
        entry is None
        or "memory_error" in entry
        or "expand_fallback" in entry
        or "analyze_error" in entry
    )


def report(owned, processed, base_dir, totals, followup_sessions=None):
    """`followup_sessions`: {routine id: gmail_mcp follow-up search sessions
    the listing ran}, counted even when no mail candidate came of them."""
    usage = Path(base_dir) / "state" / "claude-usage.jsonl"
    followup_sessions = followup_sessions or {}
    for rid in sorted(set(owned) | {r for r, n in followup_sessions.items()
                                    if n}):
        claims = [
            claim for claim in owned.get(rid, [])
            if _is_new(processed, claim["candidate"]["id"])
        ]
        totals["matched"] += len(owned.get(rid, []))
        totals["processed"] += len(claims)
        totals["skipped"] += len(owned.get(rid, [])) - len(claims)
        mcp = [c for c in claims if c["source"].get("kind") == "slack_mcp"]
        line = f"count-only routine={rid}: {len(claims)} new or changed item(s)"
        if mcp:
            default = mcp[0]["source"].get(
                "estimate_analyze_usd",
                slack_mcp.DEFAULTS["estimate_analyze_usd"],
            )
            dm_reads = sum(
                1 for c in mcp if c["candidate"]["raw"].get("dm_session")
            )
            sessions, cost = slack_mcp.plan_cost(
                len(mcp), usage, rid, default, dm_reads
            )
            saved = sum(
                1 for c in mcp if c["candidate"]["raw"].get("saved")
            )
            dms = sum(
                1 for c in mcp if c["candidate"]["raw"].get("dm_session")
            )
            line += (
                f" ({len(mcp) - dms} Slack thread(s), {dms} DM session(s), "
                f"{saved} of them saved by reaction, {sessions} planned thread "
                f"read session(s), estimated cost ${cost:.2f}; an estimate "
                "from past sessions, or estimate_analyze_usd per thread "
                "without history)"
            )
        mail = [c for c in claims if c["source"].get("kind") == "gmail_mcp"]
        if mail:
            source = mail[0]["source"]
            cfg = gmail_mcp.settings(source)
            reads = sum(
                len(claim["candidate"]["raw"]["fetch_ids"]) for claim in mail
            )
            sessions, cost = gmail_mcp.plan_cost(
                reads, len(mail), cfg["calls_per_session"], usage, rid,
                cfg["estimate_analyze_usd"],
                extra_sessions=followup_sessions.get(rid, 0),
            )
            line += (
                f" ({len(mail)} Gmail thread(s), {sessions} planned message "
                f"read session(s), estimated cost ${cost:.2f}; an estimate "
                "from past sessions, or estimate_analyze_usd per thread "
                "without history)"
            )
        elif followup_sessions.get(rid):
            line += (f" ({followup_sessions[rid]} planned gmail_mcp "
                     "follow-up search session(s))")
        mila = [c for c in claims if c["source"].get("kind") == "mila"
                and (c["source"].get("app_summary") or {}).get("mode") == "hints"]
        if mila:
            hinted = sum(1 for c in mila if c["candidate"]["raw"].get("hints"))
            line += (
                f" (Mila app hints: {hinted} with hints, "
                f"{len(mila) - hinted} transcript-only; items still waiting "
                "for hints are not candidates and are counted in the "
                "'mila: app hints' log line)"
            )
        log(line)
    log("count-only: no ledger, cursor or store was written")
    return totals
