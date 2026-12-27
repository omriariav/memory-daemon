#!/usr/bin/env python3
"""workspace-daemon — run declarative Gmail → LLM → Obsidian routines.

Every routine is a drop-in file in routines/*.yaml. Adding one is never a code change.

  daemon.py list                       show routines, enabled state, last run
  daemon.py status                     show scheduler and routine health
  daemon.py validate                   check all routine YAML
  daemon.py run [--routine ID] [-n]    process new matches now (--ignore-pause overrides state/PAUSED)
  daemon.py tick [-n]                  process only routines whose cadence is due
  daemon.py new                        interactive scaffold for a new routine
  daemon.py tui                        live terminal UI: status, pause, run, tick
  daemon.py ctl pause|resume|state     non-interactive kill switch and summary
  daemon.py inbox [--demo|--version]   unified keyboard-first inbox (needs the optional Textual extra)
  daemon.py backfill-owner-todos --routine ID --entry ENTRY [-n]
                                       file a stored meeting's owner actions as todos
  daemon.py backfill-action-review --routine ID [--entry ENTRY ...]
                                   [--since DATE] [--redo] [-n]
                                       one review todo + queue row per stored meeting
  daemon.py gmail-followups-backfill ROUTINE [-n]
                                       watch gmail_mcp threads captured before
                                       followups was turned on (no memory write)
  daemon.py retry-parked [ID | --all --yes] [--routine ID] [--list] [-n]
                                       list parked memory captures, or retry them
  daemon.py retry-unparseable [--since 3d] [--force] [--apply]
                                       Slack captures recorded as unparseable:
                                       list them (a dry run), or --apply: drop
                                       their rows and rewind the search cursors
                                       so the next runs capture them again
"""
import argparse
import contextlib
import os
import re
import signal
import sys
import traceback
import uuid
from pathlib import Path
from time import time as current_epoch

import yaml

from workspace_daemon import alerts, claude_bridge, config, gmail_mcp, identity, invalid_routines, llm, memory_sink, mila_source, preflight, replay, retry_parked, runner, slack_watch, state, status, tui, watch_joins
from workspace_daemon.actions import VALID_ACTIONS
from workspace_daemon.shell import MissingBinary, log, set_log_file

BASE_DIR = Path(__file__).resolve().parent
LOG_FILE = BASE_DIR / "logs" / "run.log"

# Scaffold defaults for `daemon.py new`. Override the vault location with
# WORKSPACE_DAEMON_VAULT_DIR so you never have to retype it.
DEFAULT_VAULT_DIR = os.environ.get("WORKSPACE_DAEMON_VAULT_DIR", str(Path.home() / "notes"))
DEFAULT_PROVIDER = os.environ.get("WORKSPACE_DAEMON_PROVIDER", "gemini")
DEFAULT_MODEL = os.environ.get("WORKSPACE_DAEMON_MODEL", "gemini/gemini-3.1-pro-preview")
DEFAULT_ACTIONS = ["apply_label", "mark_read", "unstar", "archive"]


# --- list -------------------------------------------------------------------

def _routine_last_run(routine, schedule):
    """Return the latest meaningful run marker for the routine type."""
    if config.is_maintenance(routine):
        return (
            (schedule.entries.get(routine["id"]) or {})
            .get("last_attempted_at")
        )
    return state.last_run(BASE_DIR, routine["id"])


def cmd_list(args):
    routines = config.discover(BASE_DIR)
    if not routines:
        print("no routines defined — run `daemon.py new` to scaffold one")
        return 0
    display_ids = [str(r.get("id", "")) for r in routines]
    cadence_labels = [config.schedule_label(r) for r in routines]
    schedule = state.ScheduleStore(BASE_DIR)
    width = max(len(rid) for rid in display_ids)
    cadence_width = max(7, *(len(label) for label in cadence_labels))
    print(
        f"{'ROUTINE'.ljust(width)}  {'ENABLED':<8}  "
        f"{'EVERY':<{cadence_width}}  "
        f"{'LAST RUN':<21}  DESCRIPTION"
    )
    for r, display_id, every in zip(
        routines, display_ids, cadence_labels
    ):
        enabled = "yes" if r.get("enabled", True) else "no"
        last = _routine_last_run(r, schedule) or "never"
        desc = r.get("description", "")
        print(
            f"{display_id.ljust(width)}  {enabled:<8}  "
            f"{every:<{cadence_width}}  {last:<21}  {desc}"
        )
    return 0


# --- status -----------------------------------------------------------------

def cmd_status(args):
    routines = config.discover(BASE_DIR)
    text, healthy = status.render(BASE_DIR, routines, label=args.label)
    print(text)
    return 0 if healthy else 1


# --- tui / ctl --------------------------------------------------------------

def cmd_tui(args):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("tui needs a terminal; use `daemon.py status` or `ctl state`",
              file=sys.stderr)
        return 2
    explicit = bool(args.base_dir or os.environ.get("MEMORY_DAEMON_DIR"))
    return tui.run_curses(
        Path(args.base_dir).expanduser() if args.base_dir else BASE_DIR,
        interval=args.interval, label_prefix=args.label_prefix,
        explicit=explicit)


def cmd_inbox(args):
    """Unified terminal inbox. Textual is an optional extra: imported lazily."""
    from workspace_daemon.inbox import __version__, cli  # stdlib only; no Textual yet
    if args.version:
        print(f"memory-daemon inbox {__version__}")
        return 0
    if args.empty and not args.demo:
        print("--empty only applies to --demo", file=sys.stderr)
        return 2
    if not cli.textual_available():
        print(cli.INSTALL_HINT, file=sys.stderr)
        return 2
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("inbox needs a terminal", file=sys.stderr)
        return 2
    base = Path(args.base_dir).expanduser() if args.base_dir else BASE_DIR
    if not base.is_dir():
        print(f"--base-dir {base} is not a directory", file=sys.stderr)
        return 2
    return cli.run(base, demo=args.demo, empty=args.empty)


def cmd_ctl(args):
    try:
        if args.action == "pause":
            created = state.pause(BASE_DIR, args.reason)
            print("paused" if created else "already paused")
            return 0
        if args.action == "resume":
            removed = state.resume(BASE_DIR)
            print("resumed" if removed else "was not paused")
            return 0
    except OSError as exc:
        print(f"error: cannot change state/PAUSED: {exc.strerror or exc}",
              file=sys.stderr)
        return 1
    snap = tui.Collector(BASE_DIR, args.label_prefix).snapshot()
    print(tui.summary_line(snap))
    return 0


# --- backfill-owner-todos ---------------------------------------------------

def cmd_joined(args):
    """Review watch suggestions for joined channels (see watch_joins.py)."""
    routines = {r["id"]: r for r in config.discover(BASE_DIR)}
    routine = routines.get(args.routine)
    if routine is None:
        raise config.RoutineError(f"no routine with id '{args.routine}'")
    watches = {
        source["_watch_joined_from"]: source["watch"]
        for source in config.sources(routine)
        if source.get("_watch_joined_from")
        and isinstance(source.get("watch"), str)
    }
    if len(watches) != 1:
        errors = [s["_watch_error"] for s in config.sources(routine)
                  if s.get("_watch_error")]
        print(f"{args.routine} needs exactly one watch file with joined_from "
              f"(found {len(watches)})"
              + "".join(f"; watch error: {e}" for e in errors),
              file=sys.stderr)
        return 1
    watch, = watches.values()
    try:
        if args.action == "list":
            print("\n".join(watch_joins.listing(watch)))
            return 0
        if not args.channel:
            print(f"`{args.action}` needs a channel id", file=sys.stderr)
            return 1
        do = watch_joins.approve if args.action == "add" else watch_joins.dismiss
        print(do(watch, args.channel))
    except (watch_joins.JoinedError, slack_watch.WatchError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_backfill_action_review(args):
    set_log_file(LOG_FILE)
    routines = {r["id"]: r for r in config.discover(BASE_DIR)}
    routine = routines.get(args.routine)
    if routine is None:
        raise config.RoutineError(f"no routine with id '{args.routine}'")
    problems = config.validate(routine)
    if problems:
        for p in problems:
            log(f"invalid routine: {p}")
        return 1
    llm.configure(BASE_DIR)
    identity.configure(BASE_DIR)
    try:
        result = memory_sink.backfill_action_review(
            routine, entry_ids=args.entry or (), since=args.since,
            dry_run=args.dry_run, redo=args.redo,
        )
    except RuntimeError as exc:
        log(f"error: {exc}")
        return 1
    verb = "would review" if args.dry_run else "reviewed"
    print(f"selected {result['selected']} meeting entr"
          f"{'y' if result['selected'] == 1 else 'ies'}; {verb} "
          f"{result['reviewed']} with {result['candidates']} candidate(s); "
          f"queued {result['queued']}, no actions {result['no_actions']}, "
          f"already reviewed {result['already_reviewed']}, "
          f"duplicate source {result['duplicates']}, "
          f"skipped {result['skipped']}, errors {result['errors']}")
    for entry_id in result["entry_ids"]:
        print(f"  {entry_id}")
    if result["errors"] or result["skipped"]:
        print(f"{result['errors']} failure(s), {result['skipped']} entr"
              f"{'y' if result['skipped'] == 1 else 'ies'} not found or not "
              "a meeting; see the log", file=sys.stderr)
        return 1
    return 0


def cmd_backfill_owner_todos(args):
    set_log_file(LOG_FILE)
    routines = {r["id"]: r for r in config.discover(BASE_DIR)}
    routine = routines.get(args.routine)
    if routine is None:
        raise config.RoutineError(f"no routine with id '{args.routine}'")
    problems = config.validate(routine)
    if problems:
        for p in problems:
            log(f"invalid routine: {p}")
        return 1
    llm.configure(BASE_DIR)
    identity.configure(BASE_DIR)
    try:
        result = memory_sink.backfill_owner_todos(
            routine, args.entry, dry_run=args.dry_run
        )
    except RuntimeError as exc:
        log(f"error: {exc}")
        return 1
    verb = "would file" if args.dry_run else "filed"
    count = result.get("memory_owner_todos", 0)
    print(f"{verb} {count} owner todo(s) from {args.entry}")
    problems = result.get("memory_owner_todos_error", 0)
    if problems:
        print(f"{problems} todo(s) failed; see the log", file=sys.stderr)
        return 1
    return 0


def cmd_gmail_followups_backfill(args):
    set_log_file(LOG_FILE)
    if _pause_reason(args):
        return 0
    routines = {r["id"]: r for r in config.discover(BASE_DIR)}
    routine = routines.get(args.routine)
    if routine is None:
        raise config.RoutineError(f"no routine with id '{args.routine}'")
    problems = config.validate(routine)
    if problems:
        for p in problems:
            log(f"invalid routine: {p}")
        return 1
    sources = [s for s in config.sources(routine)
               if s.get("kind") == "gmail_mcp" and s.get("followups") is True]
    if not sources:
        print("the routine has no gmail_mcp source with followups: true",
              file=sys.stderr)
        return 1
    gmail_mcp.configure(BASE_DIR)
    verb = "would record" if args.dry_run else "recorded"
    try:
        with contextlib.ExitStack() as stack:
            # Same guards as a routine run: --ignore-pause lets the bridge
            # calls through the kill switch, and the spend is charged to the
            # routine and held by its daily cap (and the global one).
            stack.enter_context(
                claude_bridge.pause_override(args.ignore_pause))
            stack.enter_context(claude_bridge.usage_scope(
                routine["id"], config.budget_cap(routine)))
            if not args.dry_run:
                # The ledger is rewritten whole: not alongside a run.
                stack.enter_context(
                    state.RunLock(BASE_DIR, name="run", wait=30))
            processed = state.Store(BASE_DIR, dry_run=args.dry_run)
            for source in sources:
                counts = gmail_mcp.backfill_followups(
                    source, processed, dry_run=args.dry_run)
                print(f"{counts['threads']} thread(s) listed, "
                      f"{counts['captured']} already captured, "
                      f"{counts['watched']} already watched; {verb} "
                      f"{counts['recorded']} watch(es), "
                      f"{counts['unwatchable']} not watchable, "
                      f"{counts['skipped_expired']} skipped_expired")
    except state.AlreadyRunning as exc:
        print(f"{exc}; retry later", file=sys.stderr)
        return 1
    except (gmail_mcp.GmailMcpError, RuntimeError) as exc:
        log(f"error: {exc}")
        return 1
    return 0


# --- retry-parked -----------------------------------------------------------

def cmd_retry_parked(args):
    if args.candidate_id and (args.all or args.list):
        print("a candidate id cannot be combined with --all or --list",
              file=sys.stderr)
        return 2
    if args.all and args.list:
        print("--all and --list cannot be combined", file=sys.stderr)
        return 2
    if args.yes and not args.all:
        print("--yes only goes with --all", file=sys.stderr)
        return 2
    routines = _routines_by_id()
    if not args.candidate_id and not args.all:
        entries = state.Store(BASE_DIR, dry_run=True).entries
        checker = retry_parked.Checker(BASE_DIR, routines)
        print(retry_parked.render(
            retry_parked.parked_rows(entries, args.routine, checker),
            retry_parked.pending_rows(entries, args.routine), checked=True,
            replaying=retry_parked.replaying_rows(entries, args.routine)))
        return 0

    def show_pace(ids, stream):
        entries = state.Store(BASE_DIR, dry_run=True).entries
        if retry_parked.paced(
                entries, ids, routines) > replay.MAX_PER_RUN:
            print(f"slack_mcp and gmail_mcp captures are offered from the "
                  f"ledger {replay.MAX_PER_RUN} a run per source, oldest "
                  "first: the rest wait for the runs after", file=stream)

    def show_skipped(skipped, stream):
        for item_id, reason in skipped:
            print(f"  skipped {item_id}: {reason}", file=stream)

    try:
        ids, skipped = retry_parked.retry(
            BASE_DIR, args.candidate_id, args.routine, args.all, dry_run=True,
            routines=routines)
        if not ids and not skipped:
            print("no parked captures"
                  + (f" for routine {args.routine}" if args.routine else ""))
            return 0
        if args.dry_run:
            print(f"would retry {len(ids)} parked capture(s), counting from 0:")
            for item_id in ids:
                print(f"  {item_id}")
            show_pace(ids, sys.stdout)
            show_skipped(skipped, sys.stdout)
            return 0
        if args.all and not args.yes:
            print(f"{len(ids)} parked capture(s) would be retried:",
                  file=sys.stderr)
            for item_id in ids:
                print(f"  {item_id}", file=sys.stderr)
            show_pace(ids, sys.stderr)
            show_skipped(skipped, sys.stderr)
            print("nothing changed; add --yes to retry them all (or --dry-run "
                  "to preview)", file=sys.stderr)
            return 1
        ids, skipped = retry_parked.retry(
            BASE_DIR, args.candidate_id, args.routine, args.all,
            routines=routines)
    except retry_parked.RetryRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    except state.AlreadyRunning as exc:
        print(f"{exc}; retry later", file=sys.stderr)
        return 1
    if ids:
        print(f"retrying {len(ids)} parked capture(s) on the next run, "
              "counting from 0:")
        for item_id in ids:
            print(f"  {item_id}")
        show_pace(ids, sys.stdout)
    else:
        print("no parked capture can be retried; nothing changed")
    show_skipped(skipped, sys.stdout)
    return 0


def cmd_retry_unparseable(args):
    routines = _routines_by_id()
    try:
        plan, backups = retry_parked.retry_unparseable(
            BASE_DIR, apply=args.apply, since=args.since, routines=routines,
            force=args.force,
            read_failed_since=args.include_read_failed_since)
    except retry_parked.RetryRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except state.AlreadyRunning as exc:
        print(f"{exc}; retry later", file=sys.stderr)
        return 1
    except state.StateError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    labels = {
        "saved": "saved by reaction, root inside the look-back",
        "ordinary": "ordinary threads and DM sessions in the window",
        "dm_read_failed": "DM sessions recorded as read failed, in the window",
    }
    print(f"cutoff: thread activity since {args.since}")
    dropped = 0
    for kind in retry_parked.KINDS:
        dropped += len(plan[kind])
        print(f"{labels[kind]}: {len(plan[kind])}"
              + _types_text(plan["types"][kind]))
    print(f"may not be listed again (save older than its look-back, kept): "
          f"{len(plan['saved_stale'])}")
    print(f"older than the cutoff, left as they are: {len(plan['older'])}")
    print(f"routine has no slack_mcp source in the config, left as they are: "
          f"{len(plan['unconfigured'])}")
    for kind in retry_parked.KINDS:
        for key in plan[kind]:
            print(f"  {key}")
    for key in plan["saved_stale"]:
        print(f"  kept (may not be listed again) {key}")
    for key, old, new in plan["rewinds"]:
        print(f"  cursor {key}: {old} -> {new}")
    if not dropped:
        print("nothing to retry")
    elif args.apply:
        print(f"dropped {dropped} row(s), rewound "
              f"{len(plan['rewinds'])} cursor(s). Copies before: "
              + ", ".join(str(b) for b in backups))
        print("the next runs read them again, up to max_threads_per_run a run")
    else:
        print("nothing changed. Add --apply to drop these rows and rewind "
              "these cursors.")
    return 0


def _types_text(types):
    return (" (" + ", ".join(f"{t}: {n}" for t, n in sorted(types.items()))
            + ")") if types else ""


def _routines_by_id():
    """The discovered routines by id; none when the config cannot be read
    (the checks that need a routine's settings then refuse their rows)."""
    try:
        return {r["id"]: r for r in config.discover(BASE_DIR)}
    except config.RoutineError:
        return {}


# --- triage-report ----------------------------------------------------------

def cmd_triage_report(args):
    from workspace_daemon import local_triage
    entries = [e for _k, e in state.Store(BASE_DIR, dry_run=True).items()]
    matrix = local_triage.report(
        entries, days=args.days, min_confidence=args.min_confidence)
    print(local_triage.render_report(matrix))
    return 0


# --- validate ---------------------------------------------------------------

def cmd_validate(args):
    routines = config.discover(BASE_DIR)
    if not routines:
        print("no routines to validate")
        return 0
    all_problems = []
    cross = config.cross_problems(routines)
    for r in routines:
        problems = config.validate(r) + cross.get(r["id"], [])
        source = Path(r["_source_file"]).name
        if problems:
            all_problems.extend(problems)
            print(f"✗ {source}")
            for p in problems:
                print(f"    {p}")
        else:
            print(f"✓ {source}")
    for warning in (config.discovery_warnings(routines)
                    + config.joined_warnings(routines)
                    + config.saved_context_warnings(routines)):
        print(f"warning: {warning}")
    if all_problems:
        print(f"\n{len(all_problems)} problem(s) found")
        return 1
    print(f"\n{len(routines)} routine(s) valid")
    return 0


# --- run --------------------------------------------------------------------

CENSUS_KIND = "slack_conversation_census"
CALENDAR_KIND = "calendar_cache"
EXTERNAL_KIND = "external_events"
GITHUB_KIND = "github"


def _maintenance_kind(routine):
    if not config.is_maintenance(routine):
        return None
    return (routine.get("maintenance") or {}).get("kind")


def _execution_groups(routines, active_ids):
    """Partition work by the lock that protects its mutable state.

    Each group runs under its own lock. The calendar cache is only scheduled
    by the `calendar` tick job (or `all`), so a long Slack census in the
    `maintenance` job never delays it; a manual `run` orders census first.
    """
    selected = [
        routine for routine in routines
        if routine.get("enabled", True) and routine["id"] in active_ids
    ]

    def ids(predicate):
        return {r["id"] for r in selected if predicate(_maintenance_kind(r))}

    return [
        (ids(lambda kind: kind is None), "run"),
        (
            ids(lambda kind: kind is not None
                and kind not in (CENSUS_KIND, CALENDAR_KIND, EXTERNAL_KIND,
                                 GITHUB_KIND)),
            "run",
        ),
        # A user command (or a `gh` poll) may run long: its own lock keeps it
        # from holding up (or being skipped by) capture.
        (ids(lambda kind: kind in (EXTERNAL_KIND, GITHUB_KIND)),
         "external-events"),
        # Within one `all` tick the cheap calendar refresh runs before the census.
        (ids(lambda kind: kind == CALENDAR_KIND), "calendar-cache"),
        (ids(lambda kind: kind == CENSUS_KIND), "slack-census"),
    ]


def _in_tick_group(routine, group):
    """Whether `tick --group <group>` considers this routine."""
    kind = _maintenance_kind(routine)
    if group == "capture":
        return kind is None
    if group == "calendar":
        return kind == CALENDAR_KIND
    if group == "maintenance":
        return kind is not None and kind != CALENDAR_KIND
    return True


def _manual_execution_groups(routines, active_ids):
    """Refresh census and calendar first, then the runner's maintenance order."""
    capture, maintenance, external, calendar, census = _execution_groups(
        routines, active_ids
    )
    capture_ids, _ = capture
    maintenance_ids, _ = maintenance
    return [
        census,
        calendar,
        external,
        (capture_ids | maintenance_ids, "run"),
    ]


def _empty_totals():
    return {
        "matched": 0, "processed": 0, "skipped": 0, "errors": 0,
        "fallbacks": 0, "pending_actions": 0, "ambiguous": 0,
        "trivial": 0, "extract_failed": 0,
    }


def _merge_totals(totals, additions):
    for key, value in additions.items():
        if isinstance(value, (int, float)):
            totals[key] = totals.get(key, 0) + value


def _count_only(routines, active_ids, ignore_pause=False, invalid=()):
    """List-only pass over capture routines: no lock, ledger, cursor or store write."""
    capture = {
        r["id"] for r in routines
        if r["id"] in active_ids and not config.is_maintenance(r)
    }
    totals = runner.run(
        BASE_DIR, routines, dry_run=True, active_ids=capture, count_only=True,
        ignore_pause=ignore_pause,
        **({"invalid": set(invalid)} if invalid else {}),
    )
    return 1 if totals["errors"] else 0


def _pause_reason(args, prefix=""):
    """Log and return the kill-switch reason when this invocation must not run."""
    reason = state.paused(BASE_DIR)
    if reason and not getattr(args, "ignore_pause", False):
        log(f"{prefix}paused: {reason}")
        return reason
    return None


def _retry_unconfirmed(args, routines):
    """One-shot: forget unconfirmed Fibery export attempts, then run on."""
    if not args.routine or args.dry_run:
        raise config.RoutineError(
            "--retry-unconfirmed needs --routine and cannot be a dry run"
        )
    routine = next((r for r in routines if r["id"] == args.routine), None)
    if routine is None:
        raise config.RoutineError(f"no routine with id '{args.routine}'")
    maintenance_cfg = routine.get("maintenance")
    if not (isinstance(maintenance_cfg, dict)
            and maintenance_cfg.get("kind") == "fibery_tasks_outbound"):
        raise config.RoutineError(
            "--retry-unconfirmed only applies to a fibery_tasks_outbound routine"
        )
    from workspace_daemon import fibery_tasks_outbound
    ids = [i.strip() for i in args.retry_unconfirmed.split(",") if i.strip()]
    path = Path(maintenance_cfg.get(
        "checkpoint", fibery_tasks_outbound.DEFAULT_CHECKPOINT)).expanduser()
    if not path.is_absolute():
        path = BASE_DIR / path
    cleared = fibery_tasks_outbound.clear_unconfirmed(path, ids)
    log(f"routine={args.routine} fibery_tasks_outbound: cleared unconfirmed "
        f"for retry: {', '.join(cleared) or 'none'}")


def _fibery_block_fixes(args, routines):
    """One-shot: settle a held Fibery task import, then run on.

    `--resolve SHOWN=KEY` pins a shown block id to its checkpoint row;
    `--mark-gone KEY` retires the row of a task deleted from Fibery. Both
    write only the routine's checkpoint.
    """
    if not args.routine or args.dry_run:
        raise config.RoutineError(
            "--resolve/--mark-gone need --routine and cannot be a dry run"
        )
    routine = next((r for r in routines if r["id"] == args.routine), None)
    if routine is None:
        raise config.RoutineError(f"no routine with id '{args.routine}'")
    maintenance_cfg = routine.get("maintenance")
    if not (isinstance(maintenance_cfg, dict)
            and maintenance_cfg.get("kind") == "fibery_tasks_inbound"):
        raise config.RoutineError(
            "--resolve/--mark-gone only apply to a fibery_tasks_inbound routine"
        )
    from workspace_daemon import fibery_tasks_inbound as inbound
    path = Path(maintenance_cfg.get(
        "checkpoint", inbound.DEFAULT_CHECKPOINT)).expanduser()
    if not path.is_absolute():
        path = BASE_DIR / path
    pairs = []
    for pair in (args.resolve or "").split(","):
        if pair.strip():
            shown, sep, key = pair.strip().partition("=")
            if not sep:
                raise config.RoutineError(
                    f"--resolve needs SHOWN=KEY pairs, got {pair.strip()!r}")
            pairs.append((shown, key))
    # The maintenance run rewrites this checkpoint under the "run" lock; a
    # scheduled tick must not overwrite the fix. The lock is released before
    # the normal run takes its own.
    try:
        with state.RunLock(BASE_DIR, name="run",
                           wait=getattr(args, "wait_lock", 0) or 30):
            for shown, key in pairs:
                inbound.resolve_block(path, shown, key)
                log(f"routine={args.routine} fibery_tasks_inbound: pinned "
                    f"{shown} to {key}")
            for key in (args.mark_gone or "").split(","):
                if key.strip():
                    inbound.mark_block_gone(path, key.strip())
                    log(f"routine={args.routine} fibery_tasks_inbound: "
                        f"marked {key.strip()} gone")
    except state.AlreadyRunning as exc:
        raise config.RoutineError(
            f"{exc}; retry later or raise --wait-lock") from None


def _has_pending_work(routines, active_ids):
    """Lock-free pre-check for trigger-driven runs (`run --if-pending`).

    Only Mila sources can answer cheaply; anything else is assumed pending so
    the flag never hides work. A source that cannot be read also counts as
    pending, so the real run surfaces the error.
    """
    ledger = state.load(BASE_DIR)
    for routine in routines:
        if routine["id"] not in active_ids:
            continue
        for source in config.sources(routine):
            if source.get("kind") != "mila":
                return True
            try:
                if mila_source.has_pending(source, ledger):
                    return True
            except Exception as exc:
                log(f"routine={routine['id']} pending pre-check failed: {exc}")
                return True
    return False


def cmd_run(args):
    set_log_file(LOG_FILE)
    count_only = getattr(args, "count_only", False)
    if count_only and args.dry_run:
        raise config.RoutineError(
            "--count-only and --dry-run cannot be combined: a dry run makes "
            "no connector call, so it has nothing to count"
        )
    if _pause_reason(args):
        return 0
    if getattr(args, "preflight", False) and not args.dry_run:
        # Explicit runs are never gated by default; --preflight opts in.
        reason = preflight.check(BASE_DIR)
        if reason:
            log(f"run skipped: {reason}")
            return 0
    if not args.dry_run and not count_only:
        config.secure_routine_files(BASE_DIR)
    routines = config.discover(BASE_DIR)
    if args.routine and args.routine not in {r["id"] for r in routines}:
        raise config.RoutineError(f"no routine with id '{args.routine}'")
    if args.include_disabled and not args.routine:
        raise config.RoutineError(
            "--include-disabled requires --routine so a broad manual run "
            "cannot accidentally arm parked routines"
        )
    if args.include_disabled:
        routines = [
            dict(routine, enabled=True)
            if routine["id"] == args.routine else routine
            for routine in routines
        ]
    other_invalid = set()
    if args.routine:
        # A targeted run (the Mila job) answers for its own routine only: its
        # problems, and the cross-checks that name it, refuse it. Another
        # routine's invalid config must not stop it; the runner still gets
        # those as ownership barriers, as in a tick.
        found = config.routine_problems(routines)
        problems = found.get(args.routine, [])
        other_invalid = set(found) - {args.routine}
        for rid in sorted(other_invalid):
            for p in found[rid]:
                log(f"invalid routine (not part of this run): {p}")
    else:
        cross = config.cross_problems(routines)
        problems = [p for r in routines
                    for p in config.validate(r) + cross.get(r["id"], [])]
    if problems:
        for p in problems:
            log(f"invalid routine: {p}")
        return 1

    if getattr(args, "retry_unconfirmed", None):
        _retry_unconfirmed(args, routines)
    if getattr(args, "resolve", None) or getattr(args, "mark_gone", None):
        _fibery_block_fixes(args, routines)
    mode = (
        " (dry-run — no LLM call, source mutation, or data/state write; "
        "operational log only)"
        if args.dry_run else ""
    )
    active_ids = (
        {args.routine}
        if args.routine else {
            routine["id"] for routine in routines
            if routine.get("enabled", True)
        }
    )
    if count_only:
        return _count_only(
            routines, active_ids, getattr(args, "ignore_pause", False),
            other_invalid,
        )
    if getattr(args, "if_pending", False) and not args.dry_run:
        if not _has_pending_work(routines, active_ids):
            log("run skipped: no new completed recording to process")
            return 0
    log(f"run start: {len(active_ids)} routine(s){mode}")
    totals = _empty_totals()
    attempted = locked = 0
    for group_ids, lock_name in _manual_execution_groups(
        routines, active_ids
    ):
        if not group_ids:
            continue
        attempted += 1
        try:
            group_totals = runner.run(
                BASE_DIR, routines, dry_run=args.dry_run,
                refresh_labels=args.refresh_labels, active_ids=group_ids,
                lock_name=lock_name,
                ignore_pause=getattr(args, "ignore_pause", False),
                wait_lock=getattr(args, "wait_lock", 0) or 0,
                **({"invalid": other_invalid} if other_invalid else {}),
            )
        except state.AlreadyRunning as exc:
            # Manual and scheduled census runs share slack-census.lock; other
            # work shares run.lock. A busy group is deferred without blocking
            # an independent group in the same manual invocation.
            skipped_ids = ", ".join(sorted(group_ids))
            log(
                f"run group={lock_name} skipped routines={skipped_ids} — "
                f"{exc}"
            )
            locked += 1
            continue
        except state.Paused as exc:
            log(f"run stopped: {exc}")
            return 0
        _merge_totals(totals, group_totals)

    verb = "would process" if args.dry_run else "processed"
    summary = (
        f"{totals['processed']} {verb}, {totals['skipped']} already-seen, "
        f"{totals['errors']} error(s)"
    )
    if totals.get("fallbacks"):
        # A fallback is a silent quality cliff, so it gets its own line in the
        # summary rather than being buried in the per-item log.
        summary += (
            f", {totals['fallbacks']} summarized from a stub "
            f"(grep expand_fallback state/processed.json)"
        )
    if totals.get("pending_actions"):
        summary += (
            f", {totals['pending_actions']} with triage still pending "
            f"(retried automatically next run)"
        )
    log(f"run done: {summary}")
    if attempted and locked == attempted:
        # Nothing ran: every group was busy. Distinct from a clean run.
        return state.EXIT_LOCKED
    return 1 if totals["errors"] else 0


def _tick_routines(tick_name, dry_run):
    """Load and validate the routines for a tick: `(routines, invalid, entries)`.

    Errors are of two kinds. A GLOBAL error cannot be pinned on one routine:
    a file that is not YAML or not a mapping, a duplicate id, an unsecurable
    routines folder, a routine with no usable `id`, a cross-check that
    crashes. It raises `config.RoutineError` ("global config error ...") and
    the tick fails, as it always did: nothing can be trusted to run. It is
    recorded (`invalid_routines.set_global`) so the inbox can say so.

    A PER-ROUTINE error (`config.routine_problems`: the routine's own
    validation and its cross-checks, including the 0600 check on the files it
    names) only takes that routine out. `invalid` is the set of ids of the
    enabled routines that failed, and `entries` their record (problems, fix
    hint, since). Each is logged, recorded for the inbox and kept out of the
    due list; the runner still gets it as an ownership barrier, so a fallback
    cannot take its items. The others run as usual. A dry run records
    nothing.
    """
    try:
        if not dry_run:
            config.secure_routine_files(BASE_DIR)
        routines = config.discover(BASE_DIR)
        unnamed = [r for r in routines
                   if not isinstance(r.get("id"), str) or not r["id"]]
        if unnamed:
            raise config.RoutineError(
                f"{Path(unnamed[0].get('_source_file', '?')).name}: id must "
                "be a non-empty string")
        found = config.routine_problems(routines)
    except Exception as exc:  # noqa: BLE001 - every kind of load failure
        why = (str(exc) if isinstance(exc, config.RoutineError)
               else f"{type(exc).__name__}: {exc}")
        message = f"global config error, no routine can run: {why}"
        if not dry_run:
            try:
                invalid_routines.set_global(BASE_DIR, message)
            except (OSError, state.StateError) as write_exc:
                log(f"{tick_name}: could not record the config error: "
                    f"{write_exc}")
        raise config.RoutineError(message) from exc
    mode = " (dry-run)" if dry_run else ""
    by_id = {r["id"]: r for r in routines}
    for rid in sorted(found):
        for problem in found[rid]:
            log(f"invalid routine: {problem}")
    if found:
        log(f"{tick_name}: skipping invalid routine(s) "
            f"{', '.join(sorted(found))}; the others run{mode}")
    entries = invalid_routines.entries(
        BASE_DIR, found,
        hints={rid: config.fix_hint(by_id[rid], problems)
               for rid, problems in found.items()},
        holds_all={rid for rid in found
                   if runner.holds_all_kinds(by_id[rid])})
    if not dry_run:
        try:
            invalid_routines.record(BASE_DIR, found, new_entries=entries)
        except (OSError, state.StateError) as exc:
            log(f"{tick_name}: could not record the invalid routine(s): "
                f"{exc}")
    return routines, set(found), entries


def cmd_tick(args):
    """Run enabled routines whose individual cadence has elapsed.

    A routine with an invalid config is skipped (see `_tick_routines`); the
    tick fails only on a global config error."""
    set_log_file(LOG_FILE)
    tick_id = uuid.uuid4().hex[:12]
    group = getattr(args, "group", "all")
    tick_name = f"tick[{tick_id}]"
    if group != "all":
        tick_name += f"({group})"
    # Tick-prefixed so `status` reads a paused tick as a healthy no-op.
    if _pause_reason(args, f"{tick_name}: "):
        return 0
    if not args.dry_run:
        # Nothing is attempted on a skip: no schedule, cursor or counter moves,
        # so the next tick simply finds the same routines due.
        reason = preflight.check(BASE_DIR)
        if reason:
            log(f"{tick_name} skipped: {reason}")
            return 0
    routines, invalid, entries = _tick_routines(tick_name, args.dry_run)

    if not args.dry_run:
        # Before the due check: a cap hit leaves routines held, and the tick
        # that would notice must not depend on anything being due. An invalid
        # routine is left out: its config is not trusted, even to be read.
        alerts.check(
            BASE_DIR, [r for r in routines if r["id"] not in invalid],
            invalid=entries)

    schedule = state.ScheduleStore(BASE_DIR, dry_run=args.dry_run)
    selected = [
        r for r in routines
        if (
            r.get("enabled", True)
            and r["id"] not in invalid
            and _in_tick_group(r, group)
        )
    ]
    due = [
        r for r in selected
        if schedule.due(r)
    ]
    if not due:
        mode = " (dry-run)" if args.dry_run else ""
        log(f"{tick_name}: no routines due{mode}")
        return 0

    due_ids = {r["id"] for r in due}
    mode = " (dry-run)" if args.dry_run else ""
    log(f"{tick_name}: due={', '.join(sorted(due_ids))}{mode}")
    totals = _empty_totals()
    # Run latency-sensitive capture before long maintenance (the Slack census
    # can take tens of minutes). Persist each group's attempt immediately, so
    # the next tick cannot repeat capture merely because maintenance was slow.
    groups = _execution_groups(routines, due_ids)
    paused_mid_tick = False
    held_all = set()
    for group_ids, lock_name in groups:
        if not group_ids:
            continue
        # Cadence is measured from the attempt's start. A 40-minute census on
        # a one-day schedule must not silently become a 24h40m schedule.
        group_started_epoch = current_epoch()
        try:
            group_totals = runner.run(
                BASE_DIR, routines, dry_run=args.dry_run,
                refresh_labels=args.refresh_labels, active_ids=group_ids,
                lock_name=lock_name,
                ignore_pause=getattr(args, "ignore_pause", False),
                invalid=invalid,
            )
        except state.AlreadyRunning as exc:
            skipped_ids = ", ".join(sorted(group_ids))
            log(
                f"{tick_name} skipped routines={skipped_ids} — "
                f"{exc}{mode}"
            )
            continue
        except state.Paused as exc:
            # Stop here, but close the tick normally so status sees a finished
            # (paused) tick rather than an incomplete one.
            log(f"{tick_name} stopped early — {exc}{mode}")
            paused_mid_tick = True
            break
        # A routine held by a cap or the pause switch did not really attempt.
        held = set(group_totals.get("held_ids", ()))
        held_all |= held
        schedule.mark_attempted(group_ids - held, now=group_started_epoch)
        _merge_totals(totals, group_totals)
    log(
        f"{tick_name} done: {totals['processed']} processed, "
        f"{totals['skipped']} already-seen, {totals['errors']} error(s)"
        # Held routines did not run: status gives them no outcome.
        f"{' held=' + ','.join(sorted(held_all)) if held_all else ''}"
        f"{' (paused)' if paused_mid_tick else ''}{mode}"
    )
    return 1 if totals["errors"] else 0


# --- new --------------------------------------------------------------------

def _ask(prompt, default=None):
    suffix = f" [{default}]" if default else ""
    while True:
        answer = input(f"{prompt}{suffix}: ").strip()
        if answer:
            return answer
        if default is not None:
            return default
        print("  (required)")


def _slug(text):
    return re.sub(r"[\s_]+", "-", re.sub(r"[^a-zA-Z0-9\s_-]", "", text).strip().lower())


def cmd_new(args):
    print("Scaffold a new routine. Enter accepts the [default].\n")
    routine_id = _slug(_ask("Routine id (kebab-case)"))
    path = config.routines_dir(BASE_DIR) / f"{routine_id}.yaml"
    if path.exists():
        print(f"error: {path} already exists", file=sys.stderr)
        return 1

    description = _ask("Description", f"Routine {routine_id}")
    query = _ask("Gmail query (e.g. from:x@y.com is:unread)")
    max_results = int(_ask("Max results per run", "20"))
    provider = _ask("LLM provider", DEFAULT_PROVIDER)
    model = _ask("LLM model", DEFAULT_MODEL)
    domains_raw = _ask("Focus domains (comma-separated, or '-' for none)", "-")
    instruction = _ask("Analysis instruction", "Summarize this email for a product leader.")
    pick_label = _ask("Let the LLM pick a Gmail label? (y/n)", "y").lower().startswith("y")
    vault_dir = _ask("Vault output directory", DEFAULT_VAULT_DIR)
    slug_prefix = _ask("Note filename slug prefix", routine_id)
    actions_raw = _ask(
        f"Actions (comma-separated from: {', '.join(sorted(VALID_ACTIONS))}; '-' for none)",
        ", ".join(DEFAULT_ACTIONS) if pick_label else "mark_read, archive",
    )

    domains = [] if domains_raw == "-" else [d.strip() for d in domains_raw.split(",") if d.strip()]
    actions = [] if actions_raw == "-" else [a.strip() for a in actions_raw.split(",") if a.strip()]

    analyze = {"provider": provider, "model": model, "max_output_tokens": 4096}
    if pick_label:
        analyze["pick_label"] = True
    if domains:
        analyze["focus_domains"] = domains
    analyze["instruction"] = instruction

    routine = {
        "id": routine_id,
        "enabled": True,
        "description": description,
        "source": {"kind": "gmail", "query": query, "max_results": max_results},
        "analyze": analyze,
        "output": {"vault_dir": vault_dir, "slug_prefix": slug_prefix},
        "actions": actions,
    }

    problems = config.validate(routine)
    if problems:
        print("\nrefusing to write — the answers produce an invalid routine:", file=sys.stderr)
        for p in problems:
            print(f"    {p}", file=sys.stderr)
        return 1

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    state.write_atomic(
        path,
        yaml.safe_dump(routine, sort_keys=False, allow_unicode=True, width=100),
        mode=0o600,
    )
    print(f"\nwrote {path}")
    print(f"preview it with: ./daemon.py run --routine {routine_id} --dry-run")
    return 0


# --- entrypoint -------------------------------------------------------------

def _on_sigterm(signum, frame):
    raise SystemExit(143)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="daemon.py", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="show routines, enabled state, last run").set_defaults(func=cmd_list)
    p_status = sub.add_parser(
        "status", help="show launchd and per-routine health"
    )
    p_status.add_argument(
        "--label",
        default=os.environ.get(
            "MEMORY_DAEMON_LAUNCHD_LABEL", status.DEFAULT_LAUNCHD_LABEL
        ),
        help="launchd label (default: %(default)s)",
    )
    p_status.set_defaults(func=cmd_status)
    default_prefix = os.environ.get(
        "MEMORY_DAEMON_LAUNCHD_LABEL", status.DEFAULT_LAUNCHD_LABEL
    )
    p_tui = sub.add_parser("tui", help="live terminal UI (status + controls)")
    p_tui.add_argument("--interval", type=float, default=2.0,
                       help="refresh seconds (default: %(default)s)")
    p_tui.add_argument("--label-prefix", default=default_prefix,
                       help="show every loaded launchd job whose label starts "
                            "with this (default: %(default)s)")
    p_tui.add_argument("--base-dir", help="control this checkout instead of "
                       "the one launchd runs (the UI then refuses to act "
                       "if they differ)")
    p_tui.set_defaults(func=cmd_tui)
    p_in = sub.add_parser(
        "inbox",
        help="unified keyboard-first inbox (pip install 'textual>=8.2,<9')",
    )
    p_in.add_argument("--version", action="store_true",
                      help="print the inbox version and exit")
    p_in.add_argument("--base-dir", help="read state and inbox.yaml from this "
                      "directory (default: this checkout)")
    p_in.add_argument("--demo", action="store_true",
                      help="run on invented data: nothing is read or written")
    p_in.add_argument("--empty", action="store_true",
                      help="with --demo, start with an empty inbox")
    p_in.set_defaults(func=cmd_inbox)
    p_ctl = sub.add_parser("ctl", help="pause, resume, or summarize state")
    p_ctl.add_argument("action", choices=("pause", "resume", "state"))
    p_ctl.add_argument("--reason", default="paused from the command line",
                       help="first line written to state/PAUSED")
    p_ctl.add_argument("--label-prefix", default=default_prefix,
                       help="launchd label prefix for `state` (default: %(default)s)")
    p_ctl.set_defaults(func=cmd_ctl)
    p_bf = sub.add_parser(
        "backfill-owner-todos",
        help="file the owner's action items of an already-captured meeting "
             "entry as todos (from its stored body)",
    )
    p_bf.add_argument("--routine", required=True,
                      help="capture routine whose memory block to use")
    p_bf.add_argument("--entry", required=True, help="meeting memory entry id")
    p_bf.add_argument("-n", "--dry-run", action="store_true",
                      help="extract and count, but write nothing to the store")
    p_bf.set_defaults(func=cmd_backfill_owner_todos)
    p_ar = sub.add_parser(
        "backfill-action-review",
        help="re-run owner-action extraction on stored meeting entries "
             "(any type) and file one review todo + queue row each",
    )
    p_ar.add_argument("--routine", required=True,
                      help="capture routine whose memory block to use")
    p_ar.add_argument("--entry", action="append", metavar="ID",
                      help="meeting memory entry id (repeatable)")
    p_ar.add_argument("--since", metavar="DATE",
                      help="every meeting entry dated on or after YYYY-MM-DD")
    p_ar.add_argument("--redo", action="store_true",
                      help="also re-extract meetings that already have a "
                           "review todo (updates it and its queue row)")
    p_ar.add_argument("-n", "--dry-run", action="store_true",
                      help="call the model and print counts and ids only; "
                           "write nothing")
    p_ar.set_defaults(func=cmd_backfill_action_review)
    p_gf = sub.add_parser(
        "gmail-followups-backfill",
        help="one-off: watch the recent gmail_mcp threads already captured "
             "before followups was turned on (searches only; no fetch, no "
             "memory write)",
    )
    p_gf.add_argument("routine", help="routine id with a gmail_mcp source "
                                      "that sets followups: true")
    p_gf.add_argument("-n", "--dry-run", action="store_true",
                      help="search and print counts only; write nothing")
    p_gf.add_argument("--ignore-pause", action="store_true",
                      help="run although state/PAUSED is set")
    p_gf.set_defaults(func=cmd_gmail_followups_backfill)
    p_jn = sub.add_parser(
        "joined",
        help="list, watch or dismiss channels suggested after you joined them",
    )
    p_jn.add_argument("--routine", required=True,
                      help="routine whose watch file has joined_from")
    p_jn.add_argument("action", nargs="?", default="list",
                      choices=["list", "add", "dismiss"])
    p_jn.add_argument("channel", nargs="?", help="channel id (add, dismiss)")
    p_jn.set_defaults(func=cmd_joined)
    p_rp = sub.add_parser(
        "retry-parked",
        help="list memory captures parked after repeated failures, or "
             "retry them from 0 on the next run",
    )
    p_rp.add_argument("candidate_id", nargs="?",
                      help="candidate id of one parked row to retry")
    p_rp.add_argument("--list", action="store_true",
                      help="list parked rows (the default without an id)")
    p_rp.add_argument("--all", action="store_true",
                      help="retry every parked row (needs --yes)")
    p_rp.add_argument("--yes", action="store_true",
                      help="confirm --all")
    p_rp.add_argument("--routine", metavar="ID",
                      help="only this routine's rows; with an id, it must "
                           "belong to this routine")
    p_rp.add_argument("-n", "--dry-run", action="store_true",
                      help="show what would be retried; write nothing")
    p_rp.set_defaults(func=cmd_retry_parked)
    p_ru = sub.add_parser(
        "retry-unparseable",
        help="list Slack captures recorded as unparseable (a dry run), or "
             "drop their ledger rows and rewind the search cursors so the "
             "next runs capture them again",
    )
    p_ru.add_argument("--since", default=retry_parked.DEFAULT_SINCE,
                      metavar="WHEN",
                      help="ordinary threads whose last activity is newer than "
                           "this (3d, 72h, a date, an RFC3339 instant; default "
                           "%(default)s); older ones are left as they are. "
                           "Saves by reaction are all included")
    p_ru.add_argument("--force", action="store_true",
                      help=f"allow a --since more than "
                           f"{retry_parked.MAX_SINCE_DAYS} days back")
    p_ru.add_argument("--include-read-failed-since", metavar="DATE",
                      default=retry_parked.DEFAULT_READ_FAILED_SINCE,
                      help="also retry DM sessions recorded as read failed "
                           "since this date (their thread read could not be "
                           "parsed before the fix; default %(default)s; "
                           "'off' to skip them)")
    p_ru.add_argument("--apply", action="store_true",
                      help="rewrite the ledger and cursors (under the run "
                           "lock, with a backup copy of each); without it "
                           "nothing changes")
    p_ru.set_defaults(func=cmd_retry_unparseable)
    p_tr = sub.add_parser(
        "triage-report",
        help="agreement of the local triage label with the paid outcome",
    )
    p_tr.add_argument("--days", type=int, default=None,
                      help="only ledger rows from the last N days")
    p_tr.add_argument("--min-confidence", type=float, default=0.85,
                      help="split small_talk rows at this confidence "
                           "(default: %(default)s)")
    p_tr.set_defaults(func=cmd_triage_report)
    sub.add_parser("validate", help="check all routine YAML").set_defaults(func=cmd_validate)
    sub.add_parser("new", help="interactive scaffold for a new routine").set_defaults(func=cmd_new)

    p_run = sub.add_parser("run", help="process new matches")
    p_run.add_argument("--routine", help="run only this routine id")
    p_run.add_argument(
        "--include-disabled",
        action="store_true",
        help="explicitly run the selected disabled routine without arming it",
    )
    p_run.add_argument("-n", "--dry-run", action="store_true",
                       help="preview only: no LLM/source mutation or data/state write; "
                            "operational log only")
    p_run.add_argument("--refresh-labels", action="store_true",
                       help="refetch the Gmail label catalog instead of using the cache")
    p_run.add_argument("--count-only", action="store_true",
                       help="list only: report new/changed items and a cost "
                            "estimate; no ledger, cursor or store write")
    p_run.add_argument("--retry-unconfirmed", metavar="ID[,ID...]|heading",
                       help="one-shot, with --routine on a fibery_tasks_outbound "
                            "routine: forget those unconfirmed export attempts "
                            "(entry ids and/or the word heading) before the run")
    p_run.add_argument("--resolve", metavar="SHOWN=KEY[,SHOWN=KEY...]",
                       help="one-shot, with --routine on a fibery_tasks_inbound "
                            "routine held on an ambiguous block id: pin the "
                            "block id Fibery shows to its checkpoint row "
                            "before the run (checkpoint only)")
    p_run.add_argument("--mark-gone", metavar="KEY[,KEY...]",
                       help="one-shot, with --routine on a fibery_tasks_inbound "
                            "routine: retire the checkpoint row of a task "
                            "deleted from Fibery before the run (no memory "
                            "change)")
    p_run.add_argument("--ignore-pause", action="store_true",
                       help="run even though state/PAUSED exists (manual override)")
    p_run.add_argument("--wait-lock", type=float, default=0, metavar="SECONDS",
                       help="if another run holds the lock, retry for up to "
                            "SECONDS before skipping (default: skip at once)")
    p_run.add_argument("--if-pending", action="store_true",
                       help="exit 0 without taking the lock when a Mila routine "
                            "has no completed, unprocessed recording")
    p_run.add_argument("--preflight", action="store_true",
                       help="apply the tick's lid-closed and offline checks "
                            "to this explicit run (off by default)")
    p_run.set_defaults(func=cmd_run)

    p_tick = sub.add_parser(
        "tick", help="run only enabled routines whose schedule is due"
    )
    p_tick.add_argument(
        "--group", choices=("all", "capture", "maintenance", "calendar"), default="all",
        help="run all due routines, capture only, maintenance only (without "
             "the calendar cache), or the calendar cache only",
    )
    p_tick.add_argument(
        "-n", "--dry-run", action="store_true",
        help="preview due routines without LLM/source mutation or data/state "
             "writes; operational log only",
    )
    p_tick.add_argument(
        "--refresh-labels", action="store_true",
        help="refetch the Gmail label catalog instead of using the cache",
    )
    p_tick.set_defaults(func=cmd_tick)

    # launchd sends SIGTERM on unload, logout, or timeout. CPython installs no
    # handler for it, so the process would die without unwinding — skipping the
    # temp-file cleanup in write_atomic. Turning it into SystemExit lets the
    # normal exception paths run.
    signal.signal(signal.SIGTERM, _on_sigterm)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (config.RoutineError, MissingBinary, state.StateError) as exc:
        log(f"error: {exc}")
        return 1
    except KeyboardInterrupt:
        log("aborted")
        return 130
    except SystemExit as exc:
        log(f"terminated by signal (exit {exc.code})")
        raise
    except Exception as exc:
        # launchd stdout/stderr intentionally go to /dev/null; unexpected
        # failures must still leave a private, actionable traceback.
        log(f"unhandled ERROR: {exc}\n{traceback.format_exc().rstrip()}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
