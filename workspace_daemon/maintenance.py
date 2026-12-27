"""Scheduled deterministic maintenance and cross-system sync routines."""
import json
from pathlib import Path

from . import (
    calendar_cache, external_events, fibery_doc_cache, fibery_tasks_inbound,
    fibery_tasks_outbound, github_watch,
    google_tasks_sync, slack_census,
    slack_cli, slack_discovery,
)
from . import config, personal
from .shell import log


def _personal_tags(base_dir):
    """Every memory.personal_tag configured on any routine or handler."""
    tags = set()
    for routine in config.discover(base_dir):
        profiles = [routine]
        handlers = routine.get("handlers")
        if isinstance(handlers, dict):
            profiles.extend(h for h in handlers.values() if isinstance(h, dict))
        for profile in profiles:
            tag = personal.personal_tag(personal.memory_cfg(profile))
            if tag:
                tags.add(tag)
    return tags


def _path(base_dir, value):
    path = Path(value).expanduser()
    return path if path.is_absolute() else Path(base_dir) / path


def run(base_dir, routine, dry_run=False):
    """Execute one validated maintenance routine and return its report."""
    routine_id = routine["id"]
    cfg = routine["maintenance"]
    kind = cfg["kind"]
    if kind == "google_tasks_sync":
        # A preview needs the real baseline to distinguish which side changed;
        # google_tasks_sync.run guarantees it never saves that checkpoint in
        # dry-run mode.
        checkpoint = _path(base_dir, cfg["checkpoint"])
        mode = "previewing" if dry_run else "syncing"
        log(f"routine={routine_id} maintenance={kind} {mode}")
        report = google_tasks_sync.run(
            cfg,
            checkpoint_path=checkpoint,
            dry_run=dry_run,
        )
        log(
            f"routine={routine_id} maintenance={kind} "
            f"tasklists={report['tasklist_count']} "
            f"google_open={report['open_google_tasks']} "
            f"memory_open={report['open_memory_todos']} "
            f"planned={len(report['planned'])} "
            f"conflicts={report['conflicts']} errors={len(report['errors'])}"
        )
        for row in report["planned"]:
            log(
                f"routine={routine_id} maintenance={kind} plan="
                + json.dumps(row, ensure_ascii=False, sort_keys=True)
            )
        for row in report["errors"]:
            log(
                f"routine={routine_id} maintenance={kind} error="
                + json.dumps(row, ensure_ascii=False, sort_keys=True)
            )
        if not report["ok"]:
            raise RuntimeError(
                "Google Tasks sync requires attention: "
                f"{report['conflicts']} conflict(s), "
                f"{len(report['errors'])} error(s)"
            )
        return report
    if kind == "calendar_cache":
        mode = "previewing" if dry_run else "refreshing"
        log(f"routine={routine_id} maintenance={kind} {mode}")
        report = calendar_cache.run(
            cfg, base_dir, dry_run=dry_run, routine_id=routine_id
        )
        log(
            f"routine={routine_id} maintenance={kind} "
            f"events={report['events']} dry_run={report['dry_run']}"
        )
        return report
    if kind == "external_events":
        mode = "previewing" if dry_run else "running"
        log(f"routine={routine_id} maintenance={kind} {mode}")
        report = external_events.run(
            cfg, base_dir, dry_run=dry_run, routine_id=routine_id
        )
        log(
            f"routine={routine_id} maintenance={kind} "
            f"source={cfg['source']} events={report['events']} "
            f"emitted={report['emitted']} dry_run={report['dry_run']}"
        )
        return report
    if kind == "github":
        mode = "previewing" if dry_run else "polling"
        log(f"routine={routine_id} maintenance={kind} {mode}")
        report = github_watch.run(
            cfg, base_dir, dry_run=dry_run, routine_id=routine_id
        )
        log(
            f"routine={routine_id} maintenance={kind} items={report['items']} "
            f"emitted={report['emitted']} baselined={report['baselined']} "
            f"done={report['skipped_done']} failed={report['failed']} "
            f"dry_run={report['dry_run']}"
        )
        return report
    if kind == "fibery_tasks_inbound":
        mode = "previewing" if dry_run else "importing"
        log(f"routine={routine_id} maintenance={kind} {mode}")
        report = fibery_tasks_inbound.run(
            cfg, base_dir,
            _path(base_dir, cfg.get("checkpoint", fibery_tasks_inbound.DEFAULT_CHECKPOINT)),
            dry_run=dry_run,
        )
        log(
            f"routine={routine_id} maintenance={kind} tasks={report['tasks']} "
            f"created={report['created']} done={report['done']} "
            f"reopened={report['reopened']} edited={report['edited']} "
            f"gone={report['gone']} pending={report['pending']} "
            f"linked={report.get('linked', 0)} dry_run={report['dry_run']}"
        )
        return report
    if kind == "fibery_doc_cache":
        mode = "previewing" if dry_run else "caching"
        log(f"routine={routine_id} maintenance={kind} {mode}")
        report = fibery_doc_cache.run(
            cfg, base_dir, dry_run=dry_run, routine_id=routine_id)
        log(
            f"routine={routine_id} maintenance={kind} docs={report['docs']} "
            f"qualifying={report['qualifying']} "
            f"refreshed={report['refreshed']} fresh={report['fresh']} "
            f"failed={report['failed']} dry_run={report['dry_run']}"
        )
        return report
    if kind == "fibery_tasks_outbound":
        mode = "previewing" if dry_run else "exporting"
        log(f"routine={routine_id} maintenance={kind} {mode}")
        report = fibery_tasks_outbound.run(
            cfg, base_dir,
            _path(base_dir, cfg.get(
                "checkpoint", fibery_tasks_outbound.DEFAULT_CHECKPOINT)),
            dry_run=dry_run, extra_exclude=_personal_tags(base_dir),
        )
        held = report.get("unconfirmed", [])
        if held:
            message = f"unconfirmed export held ({len(held)} ids)"
            log(f"routine={routine_id} maintenance={kind} ERROR: {message}: "
                + ", ".join(held))
            raise fibery_tasks_outbound.UnconfirmedHeld(
                f"{message}; check the document, then run with "
                "--retry-unconfirmed to clear")
        log(
            f"routine={routine_id} maintenance={kind} "
            f"unconfirmed={len(held)} "
            f"candidates={report['candidates']} exported={report['exported']} "
            f"already_present={report['already_present']} "
            f"mode={report['mode']} dry_run={report['dry_run']}"
        )
        return report
    if kind == "slack_discovery":
        mode = "previewing" if dry_run else "discovering"
        log(f"routine={routine_id} maintenance={kind} {mode}")
        report = slack_discovery.run(cfg, base_dir, dry_run=dry_run)
        log(
            f"routine={routine_id} maintenance={kind} "
            f"added={len(report['added'])} removed={len(report['removed'])} "
            f"kept={report['kept']} dry_run={report['dry_run']}"
        )
        for label in ("added", "removed"):
            if report[label]:
                log(
                    f"routine={routine_id} maintenance={kind} "
                    f"{label}_ids={','.join(report[label])}"
                )
        return report
    if kind != "slack_conversation_census":
        raise RuntimeError(f"unsupported maintenance kind {kind!r}")

    checkpoint = None
    if not dry_run:
        checkpoint = _path(base_dir, cfg["checkpoint"])
    mode = "previewing" if dry_run else "refreshing"
    log(
        f"routine={routine_id} maintenance={kind} {mode} "
        f"{float(cfg.get('hours', 48)):g}h fixed-window census"
    )
    report = slack_cli.run_census(
        hours=float(cfg.get("hours", 48)),
        thread_root_days=float(cfg.get("thread_root_days", 30)),
        requests_per_minute=int(cfg.get("requests_per_minute", 40)),
        checkpoint=checkpoint,
        progress=lambda message: log(f"routine={routine_id} {message}"),
    )
    log(
        f"routine={routine_id} maintenance={kind} "
        f"considered={report['considered']} active={report['active_count']} "
        f"errors={report['error_count']} fatal={report['fatal_error_count']}"
    )
    if not report["ok"]:
        fatal = slack_census.fatal_errors(report["errors"])
        raise RuntimeError(
            "Slack census has fatal coverage errors: "
            + ", ".join(
                f"{row.get('id', '?')}={row.get('error', 'unknown')}"
                for row in fatal[:10]
            )
        )
    return report
