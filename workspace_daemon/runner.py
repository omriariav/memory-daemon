"""The run loop: match → analyze → write note → ledger → triage → ledger outcome.

The ledger entry is written before triage and updated after it, so an item is
never summarized twice and never left with silently unfinished Gmail actions.
"""
import datetime
import errno
import hashlib
import json
import math
import os
import re
import time
from contextlib import ExitStack
from pathlib import Path
from email.utils import getaddresses

from . import actions, chat_text, claude_bridge, config, contacts, drive, gchat_source, gmail, identity, labels, llm, local_triage, maintenance, memory_sink, mi_source, mila_source, notes, person_briefs, slack_source, state, time_utils, triviality, whatsapp_source, whisper_source
from .count_only import report as count_report
from . import gmail_mcp, person_resolver, replay, slack_mcp, sleepclock, zoom_source
from .shell import MissingBinary, log, utc_now_iso

MAX_GMAIL_SOURCE_PEOPLE = 20
MAX_GMAIL_THREAD_MESSAGES = 50
MAX_GMAIL_THREAD_CHARS = 120_000
GMAIL_CHAT_FOLLOWUP_QUERY = 'in:inbox from:me to:me subject:"Fwd: Chat"'
_SHARED_DEPENDENCY_ERRORS = (
    "name or service not known", "temporary failure in name resolution",
    "could not resolve host", "nodename nor servname provided",
    "network is unreachable", "connection refused", "connection reset",
    "connection timed out", "timed out", "too many requests", "rate limit",
    "quota exceeded", "unauthenticated", "invalid api key",
    # claude_bridge.BridgeOutage: the call failed across a machine sleep.
    "machine slept",
    # claude_bridge tags a failed tool call whose body said so.
    "auth failed",
)
# Wait before the one retry of a connector listing that failed with a tool
# error not caused by a sleep or outage.
CONNECTOR_RETRY_DELAY_SECONDS = 10
_retry_sleep = time.sleep  # replaced in tests


def _is_shared_dependency_failure(value):
    text = str(value).casefold()
    return any(marker in text for marker in _SHARED_DEPENDENCY_ERRORS)


def _is_connector_auth_failure(value):
    """A tool error the bridge tagged "(auth failed)" and that names a connector.

    One connector's expired sign-in says nothing about the others, so it
    stops only the routine that hit it (see _run_owned), not the whole tick.
    """
    text = str(value).casefold()
    return "(auth failed)" in text and "mcp__" in text


def _retryable_tool_error(exc, source):
    """True for a connector tool error worth one more try in the same tick.

    Not for a dry run or count-only pass, a guard stop, or a failure tagged (or worded) as a
    sleep, outage, rate limit or auth problem: those would fail again.
    """
    return (
        source.get("kind") in ("slack_mcp", "gmail_mcp")
        and not source.get("_dry_run")
        and not source.get("_count_only")
        and isinstance(exc, claude_bridge.BridgeError)
        and not isinstance(exc, claude_bridge.GUARD_STOPS)
        and "tool returned an error" in str(exc)
        and not sleepclock.text_is_outage(exc)
        and not _is_shared_dependency_failure(exc)
    )


def _list_with_retry(list_candidates, source, rid, label):
    """list_candidates(source), retried once after a connector tool error.

    Listing only reads: cursors move later, in commit_points, from the
    source's final coverage, and the comms-inbox rows it may already have
    written are keyed by message, so a second pass cannot double-emit. Each
    attempt is a separate bridge call under the routine's usage scope and
    daily cap, so the retry is charged (and held) like any other call.
    """
    try:
        return list_candidates(source)
    except Exception as exc:
        if not _retryable_tool_error(exc, source):
            raise
        first = exc
        log(f"routine={rid} source={label} tool error, retrying once in "
            f"{CONNECTOR_RETRY_DELAY_SECONDS}s: {exc}")
    _retry_sleep(CONNECTOR_RETRY_DELAY_SECONDS)
    try:
        found = list_candidates(source)
    except claude_bridge.GUARD_STOPS as stop:
        # Held by a cap or the pause switch: the first failure still counts.
        log(f"routine={rid} source={label} retry held: {stop}")
        raise first from None
    except Exception as exc:
        log(f"routine={rid} source={label} retry failed: {exc}")
        raise
    log(f"routine={rid} source={label} retry succeeded")
    return found


def _catch_up_cursor_id(source):
    """Stable cursor namespace for each supported catch-up source shape."""
    kind = source["kind"]
    if kind == "gchat":
        # Preserve the original namespace for legacy unbatched configurations.
        # Once batching is configured, fingerprint the construction contract:
        # a later cutover/session change must not inherit a cursor newer than
        # the messages that need to be rebuilt under the new semantics.
        batching_scope = {
            "batch_messages": source.get("batch_messages"),
            "batch_messages_after": source.get("batch_messages_after"),
            "session_gap_minutes": source.get("session_gap_minutes"),
            "catch_up_after": source.get("catch_up_after"),
            "candidate_schema": gchat_source.CATCH_UP_SCHEMA,
        }
        if not any(
            batching_scope[key] is not None
            for key in (
                "batch_messages", "batch_messages_after",
                "session_gap_minutes",
            )
        ):
            return "gchat:all-spaces"
        digest = hashlib.sha256(
            json.dumps(
                batching_scope, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()[:16]
        return f"gchat:all-spaces:{digest}"
    if kind == "slack":
        # A cursor is valid only for the exact configured coverage. If a
        # channel or mentions are added later, the new scope bootstraps from
        # catch_up_after instead of inheriting a checkpoint that predates it.
        scope = {
            key: sorted(source.get(key, []))
            for key in (
                "channels", "ada_channels", "direct_channels", "private_channels"
            )
        }
        active_conversations = source.get("active_conversations")
        if isinstance(active_conversations, dict):
            active_conversations = dict(active_conversations)
            # Whether a stale cache may be refreshed inline changes execution,
            # not source coverage. Keep the pre-split cursor namespace so the
            # first consume-only run still validates its new census against
            # the prior discovery watermark instead of silently bootstrapping.
            active_conversations.pop("refresh_if_stale", None)
        scope.update({
            "active_conversations": active_conversations,
            "include_mentions": source.get("include_mentions") is True,
            "catch_up_after": source.get("catch_up_after"),
            "reply_roots_after": source.get("reply_roots_after"),
            # Candidate/enrichment migrations need a fresh replay from the
            # declared cutover, even when the prior cursor is already newer
            # than the affected daily entries.
            "candidate_schema": slack_source.CATCH_UP_SCHEMA,
        })
        digest = hashlib.sha256(
            json.dumps(scope, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:16]
        return f"slack:configured-scope:{digest}"
    if kind == "gmail":
        # The cursor belongs to the stable semantic query, not its runtime
        # `after:` boundary. Changing mailbox scope intentionally bootstraps a
        # new cursor from catch_up_after.
        scope = {
            "query": source.get("query"),
            "queue_query": source.get("queue_query"),
            "exclude_query": source.get("exclude_query"),
            "read_thread": source.get("read_thread") is True,
            "self_forwarded_chat_followups": (
                source.get("self_forwarded_chat_followups") is True
            ),
        }
        digest = hashlib.sha256(
            json.dumps(scope, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:16]
        return f"gmail:configured-query:{digest}"
    raise config.RoutineError(f"catch-up is not supported for source kind {kind!r}")


def _active_conversation_cursor_id(source):
    """Durable upper boundary of the last consumed Slack census snapshot."""
    return f"{_catch_up_cursor_id(source)}:discovery"


def _coverage_cursor_id(source_index, source):
    """Stable success checkpoint for one configured connector source scope."""
    scope = {
        key: value
        for key, value in source.items()
        if not str(key).startswith("_")
    }
    active_conversations = scope.get("active_conversations")
    if isinstance(active_conversations, dict):
        active_conversations = dict(active_conversations)
        active_conversations.pop("refresh_if_stale", None)
        scope["active_conversations"] = active_conversations
    digest = hashlib.sha256(
        json.dumps(scope, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]
    return f"connector-coverage:{source_index}:{digest}"


def _needs_label_catalog(routines):
    """Both LLM-chosen and configured labels are validated against the catalog."""
    return any(
        (
            effective.get("analyze", {}).get("pick_label")
            or config.configured_labels(effective)
        )
        and source.get("kind") == "gmail"
        for r in routines
        for source, effective in zip(
            config.sources(r), config.execution_routines(r)
        )
    )


def run(base_dir, routines, dry_run=False, refresh_labels=False, active_ids=None,
        lock_name="run", count_only=False, ignore_pause=False, wait_lock=0,
        invalid=None):
    """Process every enabled routine. Returns a summary dict.

    In dry-run no source or data state is mutated: no yoetz call, Gmail write,
    vault/store write, or state write. Source reads still happen so the preview
    is real; the CLI may append to its operational run log.

    `routines` is the complete routing context. `active_ids` optionally limits
    which owners may process in this invocation while still letting inactive
    domain routines protect their candidates from a due fallback sweep.

    Backstop for the state/PAUSED kill switch: the CLI checks it first, but a
    direct caller is refused here unless it passes ignore_pause.

    `invalid` is a set of routine ids the caller found invalid and already
    reported (the scheduler's per-routine validation). They never run, are not
    counted as errors of this run, and still act as ownership barriers like
    any routine that fails validation here (see `_routine_failures`), so a
    fallback cannot pick up the items they own.
    """
    reason = None if ignore_pause else state.paused(base_dir)
    if reason:
        raise state.Paused(f"paused: {reason}")
    contacts.clear_cache()
    drive.clear_identity_cache()
    identity.clear_cache()
    # A dry run mutates nothing and reads through atomic replaces, so it does
    # not need the lock and must not be blocked by a real run in progress.
    with ExitStack() as stack:
        stack.enter_context(claude_bridge.pause_override(ignore_pause))
        lock = (
            stack.enter_context(state.RunLock(base_dir, name=lock_name, wait=wait_lock))
            if not dry_run else None
        )
        return _run_locked(
            base_dir, routines, dry_run, lock, refresh_labels,
            active_ids=active_ids, count_only=count_only,
            invalid=set(invalid or ()),
        )


def _budget_hold(base_dir, routine):
    """Reason the global cap, a bad budget file, or the routine's own cap holds it."""
    return claude_bridge.budget_exhausted(
        base_dir, routine["id"], routine_cap=config.budget_cap(routine),
        include_global=config.uses_claude_bridge(routine),
    )


def _log_hold_once(base_dir, rid, message, dry_run):
    """Log a budget hold the first time each day, not on every tick."""
    path = Path(base_dir) / "state" / "budget-hold-log.json"
    today = datetime.date.today().isoformat()
    try:
        logged = json.loads(path.read_text())
        logged = logged if isinstance(logged, dict) else {}
    except (OSError, ValueError):
        logged = {}
    if logged.get(rid) == today:
        return
    log(message)
    if dry_run:
        return
    logged[rid] = today
    try:
        state.write_atomic(path, json.dumps(logged, sort_keys=True), mode=0o600)
    except OSError:
        pass


def _run_locked(base_dir, routines, dry_run, lock=None, refresh_labels=False,
                active_ids=None, count_only=False, invalid=frozenset()):
    scan_started_at = utc_now_iso()
    active_ids = set(active_ids) if active_ids is not None else {
        r["id"] for r in routines if r.get("enabled", True)
    }
    # Reported by the caller: never run, never read for their config (a bad
    # routine may be what is wrong), only kept as ownership barriers below.
    active_ids -= invalid
    # A routine over its cap becomes an inactive owner for this run: its
    # sources are still listed so fallbacks cannot take its items, but it
    # processes nothing and its catch-up cursor does not move.
    held_ids = set()
    for routine in routines:
        if routine.get("enabled", True) and routine["id"] in active_ids:
            held = _budget_hold(base_dir, routine)
            if held:
                held_ids.add(routine["id"])
                _log_hold_once(
                    base_dir, routine["id"],
                    f"routine={routine['id']} budget exhausted ({held}), holding",
                    dry_run,
                )
    active_ids -= held_ids
    active = [
        r for r in routines
        if r.get("enabled", True) and r["id"] in active_ids
    ]
    llm.configure(base_dir)
    slack_mcp.configure(base_dir)
    gmail_mcp.configure(base_dir)
    zoom_source.configure(base_dir)
    mi_source.configure(base_dir)
    whatsapp_source.configure(base_dir)
    identity.configure(base_dir)
    processed = state.Store(base_dir, dry_run=dry_run)
    cursors = state.CursorStore(base_dir, dry_run=dry_run)
    catalog = None
    label_catalog = []
    if _needs_label_catalog(active):
        catalog = labels.Catalog(base_dir, force_refresh=refresh_labels,
                                 read_only=dry_run)
        label_catalog = catalog.names()

    if not dry_run:
        state.sweep_temp_files(state.state_file(base_dir).parent)
        vaults = {
            effective.get("output", {}).get("vault_dir")
            for routine in active
            for effective in config.execution_routines(routine)
            if isinstance(effective.get("output"), dict)
        }
        for vault in vaults:
            if vault:
                state.sweep_temp_files(vault)

    totals = {"matched": 0, "processed": 0, "skipped": 0, "errors": 0,
              "fallbacks": 0, "pending_actions": 0, "ambiguous": 0,
              "trivial": 0, "extract_failed": 0}
    local_triage.reset_breaker()
    _RUN_MEMORY_FAILURES.clear()
    _RUN_SINK_STOPS.clear()
    _RUN_SINK_OK.clear()
    _RUN_ANALYZE_STOPS.clear()
    _RUN_ANALYZE_OK.clear()

    valid = []
    routing_failures = []
    cross = config.cross_problems(routines)
    for routine in routines:
        if not routine.get("enabled", True):
            parked = sum(
                1 for _, e in processed.items()
                if e.get("rule_id") == routine["id"] and e.get("actions_pending")
            )
            note = f" ({parked} item(s) with triage still parked)" if parked else ""
            log(f"routine={routine['id']} disabled, skipping{note}")
            continue
        if routine["id"] in invalid:
            log(f"routine={routine['id']} skipped: invalid config "
                "(reported by the scheduler)")
            routing_failures.extend(_routine_failures(routine))
            continue
        try:
            problems = config.validate(routine) + cross.get(routine["id"], [])
            if problems:
                raise config.RoutineError("; ".join(problems))
            if routine["id"] not in active_ids:
                valid.append(routine)
                continue
            if config.is_maintenance(routine):
                valid.append(routine)
                continue
            if catalog is not None:
                for effective in config.execution_routines(routine):
                    for name in config.configured_labels(effective):
                        _validated_label(
                            name, label_catalog, routine["id"], catalog
                        )
            _retry_pending_actions(routine, processed, dry_run, totals)
            valid.append(routine)
        except Exception as exc:  # a broken routine must not abort the rest
            totals["errors"] += 1
            log(f"routine={routine.get('id', '?')} FATAL: {exc}")
            routing_failures.extend(_routine_failures(routine))

    # Within one lock group, maintenance executes before capture sources. The
    # coordinator refreshes Slack census separately under slack-census.lock:
    # manual all-routine runs do that first, while scheduled capture consumes
    # the last completed snapshot without waiting for a long census.
    for routine in valid:
        if (
            routine["id"] not in active_ids
            or not config.is_maintenance(routine)
        ):
            continue
        try:
            with claude_bridge.usage_scope(
                routine["id"], config.budget_cap(routine)
            ):
                maintenance.run(base_dir, routine, dry_run=dry_run)
        except claude_bridge.GUARD_STOPS as exc:
            held_ids.add(routine["id"])
            log(f"routine={routine['id']} maintenance held: {exc}")
        except Exception as exc:
            totals["errors"] += 1
            log(
                f"routine={routine['id']} maintenance FATAL: {exc}"
            )

    active_source_kinds = {
        source["kind"]
        for routine in valid
        if routine["id"] in active_ids
        for source in config.sources(routine)
    }
    source_overrides = {}
    catch_up_sources = []
    slack_mcp_sources = []
    gmail_mcp_sources = []
    active_conversation_sources = []
    for routine in valid:
        routine_active = routine["id"] in active_ids
        for source_index, source in enumerate(config.sources(routine)):
            if (
                source.get("kind") == "slack_mcp"
                and "slack_mcp" in active_source_kinds
            ):
                # One cursor per query (channels, each person, mentions); the
                # source reports a watermark per cursor instead of holding.
                ids = slack_mcp.cursor_ids(source)
                legacy = slack_mcp.legacy_cursor_ids(source)
                since_map = {}
                for key, cursor_id in ids.items():
                    stamp = cursors.checkpoint(
                        routine["id"], cursor_id, "slack_mcp"
                    ) or (
                        key in legacy and cursors.checkpoint(
                            routine["id"], legacy[key], "slack_mcp"
                        )
                    )
                    # A key with no cursor is left out: it bootstraps alone.
                    if stamp:
                        since_map[key] = slack_mcp.since_for(source, stamp)
                runtime = {}
                source_overrides[(routine["id"], source_index)] = {
                    "_since_map": since_map,
                    "_slack_mcp_runtime": runtime,
                    "_routine_id": routine["id"],
                }
                if routine_active:
                    slack_mcp_sources.append(
                        (routine["id"], source_index, ids, runtime)
                    )
                continue
            if (
                source.get("kind") == "gmail_mcp"
                and "gmail_mcp" in active_source_kinds
            ):
                # One cursor for the query; the source reports a watermark.
                ids = gmail_mcp.cursor_ids(source)
                since_map = {}
                for key, cursor_id in ids.items():
                    stamp = cursors.checkpoint(
                        routine["id"], cursor_id, "gmail_mcp"
                    )
                    if stamp:
                        since_map[key] = gmail_mcp.since_for(source, stamp)
                runtime = {}
                source_overrides[(routine["id"], source_index)] = {
                    "_since_map": since_map,
                    "_gmail_mcp_runtime": runtime,
                    "_routine_id": routine["id"],
                }
                if routine_active:
                    gmail_mcp_sources.append(
                        (routine["id"], source_index, ids, runtime)
                    )
                continue
            if (
                source.get("catch_up") is not True
                or source.get("kind") not in active_source_kinds
            ):
                continue
            kind = source["kind"]
            cursor_id = _catch_up_cursor_id(source)
            checkpoint = cursors.checkpoint(
                routine["id"], cursor_id, kind,
            )
            if checkpoint:
                second, _ = time_utils.rfc3339_key(checkpoint)
                overlap = config.duration_seconds(
                    source.get("catch_up_overlap", "1h")
                )
                since = (
                    second - datetime.timedelta(seconds=overlap)
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
            else:
                since = (
                    source.get("catch_up_after")
                    or source.get("batch_messages_after")
                )
            if since:
                override = {"_since": since}
                if kind == "slack" and source.get("catch_up_after"):
                    override["_catch_up_boundary"] = source["catch_up_after"]
                if (
                    routine_active
                    and kind == "slack"
                    and source.get("active_conversations")
                ):
                    discovery_cursor_id = _active_conversation_cursor_id(source)
                    runtime = {
                        "previous_until": cursors.checkpoint(
                            routine["id"], discovery_cursor_id, kind,
                        ),
                    }
                    override["_active_conversation_runtime"] = runtime
                    active_conversation_sources.append(
                        (
                            routine["id"],
                            source_index,
                            discovery_cursor_id,
                            kind,
                            runtime,
                        )
                    )
                source_overrides[(routine["id"], source_index)] = override
                log(
                    f"routine={routine['id']} source={kind} "
                    f"{'catch-up' if routine_active else 'routing catch-up'} "
                    f"since={since}"
                )
            if routine_active:
                catch_up_sources.append(
                    (routine["id"], source_index, cursor_id, kind)
                )

    # Source adapters may need to distinguish a real run from a read-only
    # preview. Keep this runtime-only flag out of routine files and cursor
    # fingerprints (underscore-prefixed fields are deliberately ignored).
    for routine in valid:
        for source_index, source in enumerate(config.sources(routine)):
            if source.get("kind") not in active_source_kinds:
                continue
            override = source_overrides.setdefault(
                (routine["id"], source_index), {}
            )
            override["_dry_run"] = dry_run
            override["_count_only"] = count_only

    source_coverage = {}
    claims, listing_failures = _collect_claims(
        valid, totals, source_kinds=active_source_kinds,
        routing_context=routines,
        source_overrides=source_overrides,
        source_coverage=source_coverage,
        processed=processed,
    )
    active_source_stamps = {}
    for (
        routine_id,
        source_index,
        _cursor_id,
        kind,
        runtime,
    ) in active_conversation_sources:
        coverage_key = (routine_id, source_index)
        until_at = runtime.get("until_at")
        if until_at:
            active_source_stamps[coverage_key] = until_at
        elif (
            coverage_key in source_coverage
            and not source_coverage[coverage_key]
        ):
            totals["errors"] += 1
            source_coverage[coverage_key] = (
                "Slack census did not report its discovery boundary"
            )
            log(
                f"routine={routine_id} source={kind} FATAL: "
                f"{source_coverage[coverage_key]}"
            )
    routing_errors_before = totals["errors"]
    routing_holds = set()
    owned = _route_claims(
        claims, totals, failures=[*routing_failures, *listing_failures],
        held_source_keys=routing_holds,
    )
    if count_only:
        followup_sessions = {}
        for rid, _index, _ids, runtime in gmail_mcp_sources:
            followup_sessions[rid] = (
                followup_sessions.get(rid, 0)
                + runtime.get("followup_searches", 0))
        return count_report(
            owned, processed, base_dir, totals, followup_sessions)
    failed_source_keys = {
        key for key, problem in source_coverage.items() if problem
    }
    failed_source_keys.update(routing_holds)
    if totals["errors"] > routing_errors_before:
        # Ownership ambiguity cannot safely be assigned to just one claimant.
        failed_source_keys.update(
            (routine["id"], source_index)
            for routine in active
            for source_index, _source in enumerate(config.sources(routine))
        )
    valid_ids = {routine["id"] for routine in valid}
    shared_circuit = {}

    for routine in active:
        if (
            routine["id"] not in valid_ids
            or config.is_maintenance(routine)
        ):
            continue
        rid = routine["id"]
        routine_claims = owned.get(rid, [])
        with claude_bridge.usage_scope(rid, config.budget_cap(routine)) as scope:
            failed_source_keys.update(_run_owned(
                routine, routine_claims, processed, label_catalog, dry_run,
                totals, lock, catalog, base_dir, shared_circuit,
            ))
        if scope.stop is not None:
            held_ids.add(rid)

    # Memory failures are counted per candidate as they happen; whether one
    # parks is decided here, once the run knows if the same error hit other
    # candidates too (a store-wide outage parks nothing).
    try:
        _settle_memory_failures(processed, dry_run)
    except Exception as exc:  # never fail the run over the bookkeeping
        _RUN_MEMORY_FAILURES.clear()
        log(f"memory WARN: could not settle this run's memory failures: {exc}")
    # Stopped model calls are settled the same way: one candidate that stops
    # twice parks, a run in which every call stopped parks nothing.
    try:
        _settle_analyze_stops(processed, dry_run)
    except Exception as exc:  # never fail the run over the bookkeeping
        _RUN_ANALYZE_STOPS.clear()
        log(f"analyze WARN: could not settle this run's stopped calls: {exc}")
    try:
        _settle_sink_stops(processed, dry_run)
    except Exception as exc:  # never fail the run over the bookkeeping
        _RUN_SINK_STOPS.clear()
        log("memory WARN: could not settle this run's stopped model calls: "
            f"{exc}")

    try:
        _settle_unlisted_retries(
            [r for r in active if r["id"] in valid_ids
             and not config.is_maintenance(r)], processed, dry_run,
            known_ids=(
                {r["id"] for r in routines}
                if _discovery_complete(base_dir, routines) else None))
    except Exception as exc:  # never fail the run over the bookkeeping
        log(f"memory WARN: could not settle this run's retried rows: {exc}")

    # A manually self-forwarded Chat message uses Gmail's Inbox as an explicit
    # follow-up queue. Reconcile after capture so an archived item whose prior
    # sink attempt failed can first recreate its todo, then close it in this
    # same run. This still runs when the broad source query had no new items.
    for routine in valid:
        if (
            routine["id"] not in active_ids
            or config.is_maintenance(routine)
        ):
            continue
        for source in config.sources(routine):
            if source.get("self_forwarded_chat_followups") is not True:
                continue
            try:
                _reconcile_gmail_chat_followups(
                    routine, processed, dry_run=dry_run,
                )
            except Exception as exc:
                totals["errors"] += 1
                log(
                    f"routine={routine['id']} Gmail follow-up reconciliation "
                    f"FATAL: {exc}"
                )

    for key in failed_source_keys:
        if key in source_coverage and not source_coverage[key]:
            source_coverage[key] = "item processing failed"

    coverage_points = _mark_connector_sweeps(
        routines,
        valid_ids,
        active_ids,
        scan_started_at,
        dry_run,
        totals,
        cursors,
        source_coverage,
        active_source_stamps,
    )

    successful_points = [
        (routine_id, cursor_id, kind, scan_started_at)
        for routine_id, source_index, cursor_id, kind in catch_up_sources
        if not source_coverage.get((routine_id, source_index))
    ]
    successful_points.extend(coverage_points)
    for (
        routine_id,
        _source_index,
        cursor_id,
        kind,
        runtime,
    ) in active_conversation_sources:
        until_at = runtime.get("until_at")
        if until_at and not source_coverage.get((routine_id, _source_index)):
            successful_points.append(
                (routine_id, cursor_id, kind, until_at)
            )
        elif not source_coverage.get((routine_id, _source_index)):
            totals["errors"] += 1
            log(
                f"routine={routine_id} source={kind} FATAL: "
                "Slack census did not report its discovery boundary"
            )

    for rid, index, ids, runtime in slack_mcp_sources:
        if not source_coverage.get((rid, index)):
            successful_points.extend(slack_mcp.commit_points(
                rid, ids, runtime, scan_started_at, cursors
            ))

    for rid, index, ids, runtime in gmail_mcp_sources:
        if not source_coverage.get((rid, index)):
            successful_points.extend(gmail_mcp.commit_points(
                rid, ids, runtime, scan_started_at, cursors
            ))

    if successful_points:
        cursors.mark_successful_at(successful_points)
        advanced_catch_up = sum(
            1 for rid, index, _cursor, _kind in catch_up_sources
            if not source_coverage.get((rid, index))
        )
        if advanced_catch_up:
            mode = "[dry-run] would advance" if dry_run else "advanced"
            log(
                f"catch-up cursor {mode} to {scan_started_at} for "
                f"{advanced_catch_up} source(s)"
            )
    held = len(catch_up_sources) - sum(
        1 for rid, index, _cursor, _kind in catch_up_sources
        if not source_coverage.get((rid, index))
    )
    if held:
        log(f"catch-up cursor held for {held} failed source(s)")

    if held_ids:
        totals["held_ids"] = sorted(held_ids)
    return totals


_LOGGED_MALFORMED_DISABLED = set()


def _has_malformed_source(routine):
    """True when the routine's sources cannot be read as mappings: a `source`
    that is not a mapping, a `sources` that is not a list or tuple, or an
    entry that is not a mapping. (`config.sources` reads such a `source` or
    `sources` as no sources at all.)"""
    if "source" in routine and not isinstance(routine["source"], dict):
        return True
    if "sources" in routine and not isinstance(
            routine["sources"], (list, tuple)):
        return True
    return any(not isinstance(source, dict)
               for source in config.sources(routine))


def _mark_connector_sweeps(routines, valid_ids, active_ids, scan_started_at,
                           dry_run, totals, cursors, source_coverage,
                           active_source_stamps=None):
    """Advance connector health only to the oldest fully covered scope.

    A connector prompt is reusable by partial routines, so merely reading one
    does not prove connector-wide coverage.  ``connector_sweep: true`` names
    the routine that publishes health for the configured source.  Every
    enabled routine source of that kind participates in the safe watermark:
    active sources contribute this run's start (or their actual fixed-snapshot
    boundary), while inactive owners retain their prior successful checkpoint.
    """
    active_source_stamps = active_source_stamps or {}
    active_source_kinds = {
        source.get("kind")
        for routine in routines
        if (
            routine.get("enabled", True)
            and routine.get("id") in valid_ids
            and routine.get("id") in active_ids
        )
        for source in config.sources(routine)
    }
    declarations = {}
    duplicate_keys = set()
    connector_kinds = set()
    for routine in routines:
        if not routine.get("enabled", True) or routine["id"] not in valid_ids:
            continue
        analyze = routine.get("analyze") or {}
        if analyze.get("connector_sweep") is not True:
            continue
        connector = analyze.get("instruction_from_connector")
        # A targeted run of an unrelated source must not publish connector
        # health from old checkpoints. This could otherwise advance
        # `last_pulled` even though that connector was never queried.
        if connector not in active_source_kinds:
            continue
        store = memory_sink.memory_cfg(routine).get("store")
        key = (store, connector)
        if not store or not connector:
            continue
        if key in declarations:
            duplicate_keys.add(key)
            totals["errors"] += 1
            log(
                f"routine={routine['id']} connector state FATAL: duplicate "
                f"{connector!r} sweep publisher also declared by "
                f"{declarations[key]['id']}"
            )
            continue
        declarations[key] = routine
        connector_kinds.add(connector)

    for routine in routines:
        rid = routine.get("id", "?")
        if (
            not routine.get("enabled", True)
            or rid not in valid_ids
            or rid not in active_ids
        ):
            continue
        for source_index, source in enumerate(config.sources(routine)):
            if source.get("kind") not in connector_kinds:
                continue
            coverage_key = (rid, source_index)
            if (
                coverage_key not in source_coverage
                or source_coverage[coverage_key]
            ):
                continue
            window_seconds = _fixed_window_seconds(source)
            if window_seconds is None:
                continue
            cursor_id = _coverage_cursor_id(source_index, source)
            previous = cursors.checkpoint(
                rid, cursor_id, source["kind"]
            )
            if not previous:
                continue  # first successful run establishes the bootstrap
            stamp = active_source_stamps.get(
                coverage_key, scan_started_at
            )
            stamp_second, _ = time_utils.rfc3339_key(stamp)
            boundary = stamp_second - datetime.timedelta(
                seconds=window_seconds
            )
            if time_utils.rfc3339_key(previous) < (boundary, 0):
                source_coverage[coverage_key] = (
                    "fixed-window gap since prior successful scan"
                )

    coverage_points = []
    for routine in routines:
        if not (
            routine.get("enabled", True)
            and routine["id"] in valid_ids
            and routine["id"] in active_ids
        ):
            continue
        for source_index, source in enumerate(config.sources(routine)):
            coverage_key = (routine["id"], source_index)
            if not (
                source.get("kind") in connector_kinds
                and coverage_key in source_coverage
                and not source_coverage.get(coverage_key)
            ):
                continue
            coverage_points.append((
                routine["id"],
                _coverage_cursor_id(source_index, source),
                source["kind"],
                active_source_stamps.get(coverage_key, scan_started_at),
            ))

    for (store, connector), sweep in declarations.items():
        if (store, connector) in duplicate_keys:
            continue
        stamps = []
        blockers = []
        for routine in routines:
            rid = routine.get("id", "?")
            if rid not in valid_ids and _has_malformed_source(routine):
                # An invalid routine with a source that is not even a mapping
                # (or a `source`/`sources` of the wrong type): its kind cannot
                # be read, so it may be one of this connector's. Hold the
                # watermark back.
                blockers.append(f"{rid} invalid")
                if not routine.get("enabled", True) \
                        and rid not in _LOGGED_MALFORMED_DISABLED:
                    # Nothing else reports a disabled routine: say so once.
                    _LOGGED_MALFORMED_DISABLED.add(rid)
                    log(f"routine {rid} (disabled) has a malformed source; "
                        f"holding the {connector} watermark")
            for source_index, source in enumerate(config.sources(routine)):
                if not isinstance(source, dict) \
                        or source.get("kind") != connector:
                    continue
                cursor_id = _coverage_cursor_id(source_index, source)
                if not routine.get("enabled", True):
                    blockers.append(f"{rid}[{source_index}] disabled")
                    continue
                if rid not in valid_ids:
                    blockers.append(f"{rid}[{source_index}] invalid")
                    continue
                if rid in active_ids:
                    coverage_key = (rid, source_index)
                    if coverage_key not in source_coverage:
                        blockers.append(
                            f"{rid}[{source_index}] was not listed"
                        )
                    elif source_coverage[coverage_key]:
                        blockers.append(
                            f"{rid}[{source_index}] "
                            f"{source_coverage[coverage_key]}"
                        )
                    else:
                        stamps.append(
                            active_source_stamps.get(
                                coverage_key, scan_started_at
                            )
                        )
                    continue
                checkpoint = cursors.checkpoint(rid, cursor_id, connector)
                if checkpoint:
                    stamps.append(checkpoint)
                else:
                    blockers.append(f"{rid}[{source_index}] never completed")

        if blockers or not stamps:
            detail = ", ".join(blockers) if blockers else "no covered sources"
            log(
                f"routine={sweep['id']} connector {connector!r} not marked "
                f"pulled: incomplete configured coverage ({detail})"
            )
            continue
        watermark = min(stamps, key=time_utils.rfc3339_key)
        try:
            memory_sink.mark_connector_pulled(
                sweep, watermark, dry_run=dry_run
            )
        except Exception as exc:
            totals["errors"] += 1
            for routine in routines:
                if routine.get("id") not in active_ids:
                    continue
                for source_index, source in enumerate(config.sources(routine)):
                    if isinstance(source, dict) \
                            and source.get("kind") == connector:
                        source_coverage[(routine["id"], source_index)] = (
                            f"connector mark-pulled failed: {exc}"
                        )
            log(
                f"routine={sweep['id']} connector state FATAL: {exc}"
            )
    return [
        point for point in coverage_points
        if not any(
            routine.get("id") == point[0]
            and _coverage_cursor_id(source_index, source) == point[1]
            and source_coverage.get((point[0], source_index))
            for routine in routines
            for source_index, source in enumerate(config.sources(routine))
            if isinstance(source, dict)
        )
    ]


# --- sources ----------------------------------------------------------------
# A source lists candidates cheaply (id + title only), then fetches one item's
# full content on demand. Listing stays cheap so dedupe can skip most work.

def _gmail_candidates(source):
    query = source["query"]
    exclude_query = source.get("exclude_query")
    if exclude_query:
        query = f"({query}) ({exclude_query})"
    since = source.get("_since")
    if since:
        second, _ = time_utils.rfc3339_key(since)
        windowed = f"({query}) after:{int(second.timestamp())}"
        queue_query = source.get("queue_query")
        if queue_query and exclude_query:
            queue_query = f"({queue_query}) ({exclude_query})"
        query = (
            f"({queue_query}) OR ({windowed})"
            if queue_query else windowed
        )
    options = {}
    if "list_timeout_seconds" in source:
        options["timeout"] = source["list_timeout_seconds"]
    threads = gmail.search(query, source.get("max_results", 20), **options)
    candidates = []
    seen = set()
    for thread in threads:
        thread = dict(thread)
        if source.get("_gmail_chat_followup_listing") is True:
            thread["_gmail_chat_followup_candidate"] = True
        message_id = thread["message_id"]
        if message_id in seen:
            continue
        seen.add(message_id)
        candidates.append({
            "id": message_id,
            "title": chat_text.redact_secrets(thread.get("subject", "")),
            "raw": thread,
        })
    return candidates


def _address_set(value):
    return {
        email.strip().casefold()
        for _, email in getaddresses([value or ""])
        if "@" in email
    }


def _gmail_chat_followup_state(headers, labels):
    """Identify Gmail's manually self-forwarded Google Chat queue item."""
    subject = (headers.get("subject") or "").strip().casefold()
    normalized_labels = {
        str(label).strip().upper() for label in labels or [] if str(label).strip()
    }
    senders = _address_set(headers.get("from"))
    recipients = _address_set(headers.get("to"))
    manual = (
        (subject == "fwd: chat" or subject.startswith("fwd: chat "))
        and bool(senders & recipients)
        and "SENT" in normalized_labels
    )
    return manual, manual and "INBOX" in normalized_labels


def _email_source_people(*header_sets):
    """Verified-identity candidates from structured Gmail address headers.

    These addresses are not trusted as person slugs by themselves.  The memory
    sink resolves each exact address through the Workspace directory before it
    lets the extraction model link the person.
    """
    people = []
    seen = set()
    for headers in header_sets:
        for field in ("from", "to", "cc"):
            value = headers.get(field) or ""
            for name, email in getaddresses([value]):
                normalized = email.strip().casefold()
                if not normalized or "@" not in normalized or normalized in seen:
                    continue
                seen.add(normalized)
                if len(people) >= MAX_GMAIL_SOURCE_PEOPLE:
                    return people, True
                people.append({
                    "email": normalized,
                    "name": " ".join(name.split()),
                    "role": field,
                })
    return people, False


def _gmail_thread_body(messages):
    """Render bounded chronological thread context, favoring recent messages.

    Gmail reply bodies commonly quote the entire history. Strip only the
    corroborated quote markers we already trust, then keep the newest messages
    that fit below the prompt-safety ceiling. The coverage metadata prevents
    the model from treating a bounded thread as complete.
    """
    rendered_newest_first = []
    chars = 0
    body_truncated = False
    total = len(messages)

    for index in range(total - 1, max(-1, total - MAX_GMAIL_THREAD_MESSAGES - 1), -1):
        message = messages[index]
        headers = message.get("headers") or {}
        message_body, _ = _strip_quoted_history(message.get("body") or "")
        lines = [f"--- Message {index + 1} of {total} ---"]
        for label, field in (
            ("From", "from"),
            ("To", "to"),
            ("Cc", "cc"),
            ("Date", "date"),
            ("Subject", "subject"),
        ):
            value = headers.get(field)
            if value:
                lines.append(f"{label}: {value}")
        segment = "\n".join(lines) + "\n\n" + message_body.strip()
        separator_cost = 2 if rendered_newest_first else 0
        remaining = MAX_GMAIL_THREAD_CHARS - chars - separator_cost
        if remaining <= 0:
            break
        if len(segment) > remaining:
            if rendered_newest_first:
                break
            marker = "\n\n[message body truncated by Gmail thread safety limit]"
            segment = segment[:max(0, remaining - len(marker))].rstrip() + marker
            body_truncated = True
        rendered_newest_first.append(segment)
        chars += len(segment) + separator_cost

    rendered = list(reversed(rendered_newest_first))
    included = len(rendered)
    truncated = body_truncated or included < total
    prefix = ""
    if truncated:
        prefix = (
            f"[Thread coverage: supplied {included} of {total} messages; "
            "older content may be omitted.]\n\n"
        )
    return prefix + "\n\n".join(rendered), included, truncated


def _gmail_fetch(routine, source, candidate):
    message_id = candidate["id"]
    thread_id = candidate["raw"].get("thread_id", message_id)
    thread_messages = None
    routed_thread = candidate["raw"].get("_gmail_routed_thread") is True
    if source.get("read_thread") or routed_thread:
        thread = gmail.read_thread(thread_id)
        thread_messages = thread.get("messages") or []
        if not thread_messages:
            raise RuntimeError(f"no content: Gmail thread {thread_id} has no messages")
        if routed_thread:
            # Routing is thread-scoped, but the ledger and Gmail actions are
            # message-scoped. Always process the thread's actual newest message
            # so an older specialized match cannot hide or mutate the wrong
            # reply. The complete bounded thread remains the analysis body.
            msg = thread_messages[-1]
            message_id = msg.get("id") or message_id
        else:
            msg = next(
                (
                    entry for entry in thread_messages
                    if entry.get("id") == message_id
                ),
                thread_messages[-1],
            )
    else:
        msg = gmail.read_message(message_id)
    headers = msg.get("headers", {})
    if thread_messages is not None:
        body, included, thread_truncated = _gmail_thread_body(thread_messages)
        # Identity enrichment is capped. Favor the latest participants so a
        # long-lived thread cannot crowd out the people involved in its current
        # request with an old distribution list.
        people_headers = [
            entry.get("headers") or {} for entry in reversed(thread_messages)
        ]
    else:
        body = msg.get("body") or ""
        included = None
        thread_truncated = False
        people_headers = [headers]
    # Gmail can carry credentials in ordinary text (HR onboarding emails are a
    # common example). Redact before the body or subject can reach a model,
    # logs, notes, or the memory store. The original message remains in Gmail.
    body = chat_text.redact_secrets(body)
    subject = chat_text.redact_secrets(headers.get("subject", ""))
    date = notes.email_date(headers)
    gmail_labels = sorted({str(label) for label in msg.get("labels") or []})
    manual_chat_followup, chat_followup_active = _gmail_chat_followup_state(
        headers, gmail_labels,
    )
    queue_candidate = (
        (candidate.get("raw") or {}).get("_gmail_chat_followup_candidate")
        is True
    )
    if source.get("self_forwarded_chat_followups") is True and queue_candidate:
        # The dedicated Gmail query already established from:me, to:me,
        # subject and Inbox state. Trust it when aliases prevent raw From/To
        # headers from intersecting exactly.
        manual_chat_followup = True
        chat_followup_active = True
    managed_chat_followup = (
        source.get("self_forwarded_chat_followups") is True
        and manual_chat_followup
    )
    source_people, source_people_truncated = _email_source_people(*people_headers)

    item = {
        "id": message_id,
        "source_kind": "gmail",
        "title": subject,
        "date": date,
        "body": body,
        "frontmatter": {
            "gmail_message_id": message_id,
            "gmail_thread_id": thread_id,
            "gmail_link": f"https://mail.google.com/mail/u/0/#inbox/{thread_id}",
            "email_from": headers.get("from", ""),
            "email_to": headers.get("to", ""),
            "email_cc": headers.get("cc", ""),
            "email_subject": subject,
            "email_date": headers.get("date", ""),
            "gmail_labels": gmail_labels,
            "gmail_manual_chat_followup": manual_chat_followup,
            "gmail_chat_followup_managed": managed_chat_followup,
            "gmail_chat_followup_active": chat_followup_active,
            "source_people": source_people,
            "source_people_truncated": source_people_truncated,
        },
    }
    snippet = msg.get("snippet")
    if isinstance(snippet, str) and snippet.strip():
        # Gmail's own snippet (a short excerpt of the body) for the inbox row,
        # redacted like the subject. It rides beside the item, never in the
        # note frontmatter, and only the capture event reads it.
        item["gmail_snippet"] = chat_text.redact_secrets(snippet)
    if thread_messages is not None:
        item["frontmatter"].update({
            "gmail_thread_message_count": len(thread_messages),
            "gmail_thread_messages_included": included,
            "gmail_thread_truncated": thread_truncated,
        })

    stream = _stream_for(routine, item)
    message_updates = bool(stream.get("message_updates"))
    if message_updates:
        # Some recurring reports deliberately reuse one Gmail thread: every
        # reply is a new report, while its body still contains the quoted
        # history. Keep the new message as the ledger/memory identity and never
        # let prior weeks leak into the analysis.
        item["source_id"] = f"gmail:{message_id}"
        item["body"], removed = _strip_quoted_history(item["body"])
        if removed:
            item["frontmatter"]["quoted_history_removed"] = True

    report_date = _report_date_from_subject(subject) if stream else None
    # Gmail's root message id equals its thread id. Comparing those identities
    # recognizes replies without guessing from localized or gateway-modified
    # subject prefixes such as AW:, SV:, Re[2]:, or [EXTERNAL] Re:.
    reply_is_new_report = message_updates and message_id != thread_id
    if reply_is_new_report:
        # A reused subject can still carry the first report's date weeks later.
        # For an explicitly message-oriented stream, the reply itself is the
        # new report, so its Gmail date is the truthful event date.
        item["frontmatter"]["report_date"] = date
        if report_date and report_date != date:
            item["frontmatter"]["subject_report_date"] = report_date
    elif report_date:
        # A reply can make Gmail's message date weeks newer than the report it
        # contains. Recurring streams with an explicit subject date should be
        # filed and stored under that report period, while the raw email header
        # remains available in `email_date`.
        item["date"] = report_date
        item["frontmatter"]["report_date"] = report_date
    if stream.get("title"):
        # A stable stream name beats the raw subject, which carries RE:/FW:
        # prefixes and its own embedded date — both of which make for noisy,
        # unsortable filenames.
        item["title"] = stream["title"]
        item["frontmatter"]["stream"] = stream["title"]

    expand = source.get("expand")
    if expand:
        item["frontmatter"]["expanded"] = False
        _expand_from_drive(expand, item, subject, date)

    if not item["body"].strip():
        # gws returns the plain-text part only; HTML-only mail comes back empty.
        # Skipping without recording state means a later fix picks it up again.
        raise RuntimeError("no content: empty message body and no expanded document")
    return item


def _expand_from_drive(expand, item, subject, date):
    """Replace the email body with the linked Drive doc's tabs, in place.

    The notification email is a stub — for Gemini notes it carries only the
    "Quick notes" tab, and its link to the doc lives solely in the HTML part
    that the plain-text read omits. Resolve that HTML link directly when the
    installed gws supports it, with precise title/date search as a fallback.
    """
    match = re.search(expand["title_from_subject"], subject)
    title = match.group("title").strip() if match else None
    if not title:
        _missing(expand, item, f"subject {subject!r} did not match title_from_subject")
        return

    # Apply the clean title even if the doc lookup fails, so a fallback note is
    # still filed as meeting-notes-<date>-<meeting> rather than the raw subject.
    item["title"] = title

    doc = _linked_google_doc(item["id"])
    lookup = "gmail-link" if doc else "title-date-search"
    if not doc:
        doc = drive.find_doc(
            title,
            name_contains=expand.get("name_contains"),
            on_date=date,
        )
    if not doc:
        _missing(expand, item, f"no Drive doc found for {title!r}")
        return

    document = drive.info(doc["id"])
    doc_title = document.get("title") or doc.get("name", "")
    meeting_date = drive.date_from_name(doc_title)
    if meeting_date:
        # Notification delivery can lag the meeting by a day. The generated
        # document name records the actual occurrence date and is the same
        # authority used by standalone Drive-document sources.
        item["date"] = meeting_date
        item["frontmatter"]["meeting_date"] = meeting_date
    body, read = drive.read_tabs(
        doc["id"],
        expand.get("tabs"),
        document=document,
    )
    if not body.strip():
        _missing(expand, item, f"doc {doc['id']} had no text in the requested tabs")
        return

    owner_emails = _drive_owner_emails(doc["id"])
    item["body"] = body
    item["frontmatter"].update({
        "expanded": True,
        "drive_file_id": doc["id"],
        "drive_link": doc.get("web_link", ""),
        "doc_title": doc_title,
        "doc_tabs": read,
        "doc_lookup": lookup,
    })
    if owner_emails:
        item["frontmatter"]["drive_owner_emails"] = owner_emails
    if doc.get("linked_tab_ids"):
        item["frontmatter"]["doc_linked_tab_ids"] = doc["linked_tab_ids"]
    normalized_read = {" ".join(tab.split()).casefold() for tab in read}
    missing_tabs = [
        tab
        for tab in (expand.get("tabs") or [])
        if " ".join(tab.split()).casefold() not in normalized_read
    ]
    if missing_tabs:
        log(f"doc={doc['id']} tabs not present, skipped: {', '.join(missing_tabs)}")


def _drive_owner_emails(doc_id):
    """Best-effort owner metadata; identity enrichment must not lose the note."""
    try:
        metadata = drive.file_info(doc_id)
    except Exception as exc:
        log(f"WARN doc={doc_id} Drive owner lookup failed: {exc}")
        return []
    return list(dict.fromkeys(
        str(owner).strip().casefold()
        for owner in metadata.get("owners", [])
        if isinstance(owner, str) and "@" in owner
    ))


def _linked_google_doc(message_id):
    """Resolve the meeting Doc directly from the notification's HTML links.

    workspace-cli v1.40.1 added this read-only path. Search remains a fallback
    for old notifications or older CLI installs, but a link is authoritative
    when present and avoids title punctuation/indexing failures.
    """
    try:
        links = [
            link
            for link in gmail.links(message_id)
            if link.get("google_docs_id")
        ]
    except Exception as exc:
        log(
            f"WARN message_id={message_id} direct Gmail link lookup failed; "
            f"falling back to Drive search: {exc}"
        )
        return None
    if not links:
        return None

    preferred = [
        link
        for link in links
        if (link.get("text") or "").strip().casefold()
        in {"open meeting notes", "notes by gemini"}
    ]
    chosen = (preferred or links)[0]
    doc_id = chosen["google_docs_id"]
    distinct = {link["google_docs_id"] for link in links}
    if len(distinct) > 1:
        log(
            f"WARN message_id={message_id} contains {len(distinct)} Google Docs; "
            f"using meeting-notes link {doc_id}"
        )
    return {
        "id": doc_id,
        "web_link": chosen.get("href", ""),
        "linked_tab_ids": sorted({
            link["tab_id"]
            for link in links
            if link.get("google_docs_id") == doc_id and link.get("tab_id")
        }),
    }


def _missing(expand, item, reason):
    """Handle a failed expansion per on_missing: fall back to the stub, or fail.

    A fallback is a quiet quality cliff — the stub is a fraction of the document
    — so it is recorded on the note, in state, and in the run summary rather
    than being indistinguishable from a full expansion. `on_missing: error`
    skips the item instead, leaving it in the queue to retry.
    """
    if expand.get("on_missing", "body") == "error":
        raise RuntimeError(f"expand failed: {reason}")
    item["expand_fallback"] = reason
    log(f"WARN routine fell back to the email stub — {reason}")


def _gmail_mcp_fetch(routine, source, candidate):
    """Build a `gmail`-shaped item from a thread read through the connector."""
    thread = gmail_mcp.fetch(routine, candidate, source)
    messages = thread["messages"]
    thread_id = thread["thread_id"]
    newest = messages[-1]
    message_id = newest["id"]
    headers = newest["headers"]
    thread_messages = [
        {"id": m["id"], "headers": m["headers"], "body": m["body"]}
        for m in messages
    ]
    reading_thread = source.get("read_thread", True) is not False
    if reading_thread:
        body, included, thread_truncated = _gmail_thread_body(thread_messages)
        if thread["omitted"]:
            body = (
                f"[{thread['omitted']} earlier message(s) of this thread "
                f"were not read.]\n\n{body}"
            )
            thread_truncated = True
        if thread.get("withheld"):
            body = (
                f"[{thread['withheld']} message(s) of this thread were "
                "withheld: the sender could not be verified.]\n\n" + body
            )
        people_headers = [m["headers"] for m in reversed(thread_messages)]
    else:
        body = newest["body"]
        people_headers = [headers]
    body = chat_text.redact_secrets(body)
    subject = chat_text.redact_secrets(headers.get("subject", ""))
    source_people, source_people_truncated = _email_source_people(*people_headers)
    item = {
        "id": candidate["id"],
        "source_id": f"gmail:{thread_id}",
        "source_kind": "gmail",
        "title": subject,
        "date": notes.email_date(headers),
        "body": body,
        "frontmatter": {
            "gmail_message_id": message_id,
            "gmail_thread_id": thread_id,
            "gmail_link": f"https://mail.google.com/mail/u/0/#inbox/{thread_id}",
            "email_from": headers.get("from", ""),
            "email_to": headers.get("to", ""),
            "email_cc": headers.get("cc", ""),
            "email_subject": subject,
            "email_date": headers.get("date", ""),
            "gmail_labels": [],
            "gmail_manual_chat_followup": False,
            "gmail_chat_followup_managed": False,
            "gmail_chat_followup_active": False,
            "source_people": source_people,
            "source_people_truncated": source_people_truncated,
        },
    }
    if reading_thread:
        item["frontmatter"].update({
            "gmail_thread_message_count": len(messages) + thread["omitted"],
            "gmail_thread_messages_included": included,
            "gmail_thread_truncated": thread_truncated,
        })
    if source.get("saved_request") is True:
        item["frontmatter"]["saved_request"] = True
    if not item["body"].strip():
        raise RuntimeError("no content: empty message body")
    return item


def _drive_candidates(source):
    files = drive.search(
        source["query"],
        max_results=source.get("max_results", 50),
        mime_type=source.get("mime_type", drive.GOOGLE_DOC_MIME),
        name_contains=source.get("name_contains"),
    )
    return [{"id": f["id"], "title": f.get("name", ""), "raw": f} for f in files]


def _drive_fetch(routine, source, candidate):
    doc_id = candidate["id"]
    meta = candidate["raw"]
    name = meta.get("name", "")
    wanted = source.get("tabs")
    body, read = drive.read_tabs(doc_id, wanted)
    if not body.strip():
        raise RuntimeError(f"no text in tabs {wanted or 'all'} (available: {drive.tabs(doc_id)})")
    if wanted:
        missing = [t for t in wanted if t not in read]
        if missing:
            log(f"doc={doc_id} tabs not present, skipped: {', '.join(missing)}")
    owner_emails = _drive_owner_emails(doc_id)
    frontmatter = {
        "drive_file_id": doc_id,
        "drive_link": meta.get("web_link", ""),
        "doc_title": name,
        "doc_tabs": read,
        "doc_modified": meta.get("modified", ""),
    }
    if owner_emails:
        frontmatter["drive_owner_emails"] = owner_emails
    return {
        "id": doc_id,
        "source_kind": "drive_docs",
        "title": drive.meeting_title(name),
        "date": drive.date_from_name(name) or (meta.get("modified") or "")[:10],
        "body": body,
        "frontmatter": frontmatter,
    }


SOURCES = {
    "gmail": (_gmail_candidates, _gmail_fetch),
    "drive_docs": (_drive_candidates, _drive_fetch),
    "slack": (slack_source.candidates,
              lambda routine, source, candidate: slack_source.fetch(
                  routine, candidate, source)),
    "gchat": (gchat_source.candidates,
              lambda routine, source, candidate: gchat_source.fetch(routine, candidate)),
    "slack_mcp": (slack_mcp.candidates,
                  lambda routine, source, candidate: slack_mcp.fetch(
                      routine, candidate, source)),
    "gmail_mcp": (gmail_mcp.candidates, lambda routine, source, candidate:
                  _gmail_mcp_fetch(routine, source, candidate)),
    "mila": (mila_source.candidates, mila_source.fetch),
    "whisper": (whisper_source.candidates, whisper_source.fetch),
    "zoom": (zoom_source.candidates, zoom_source.fetch),
    "mi": (mi_source.candidates, mi_source.fetch),
    "whatsapp": (whatsapp_source.candidates, whatsapp_source.fetch),
}

# Transcript connectors share one protocol beyond enumeration: a Calendar
# match gate before analysis, and current-state receipts under
# state/transcriptions/.  Every ``kind == "mila"`` special case below must
# apply to the whole family, so membership lives in one map.
TRANSCRIPT_SOURCES = {
    "mila": mila_source,
    "whisper": whisper_source,
}


# Cursor sources whose retried captures are offered from the ledger
# (replay.py): the failing or parked row of one keeps how its item was listed.
REPLAY_SOURCES = {
    "slack_mcp": slack_mcp,
    "gmail_mcp": gmail_mcp,
}


def _keep_replay(record, source, candidate):
    """Onto the failing or parked `record` of a REPLAY_SOURCES candidate: how
    it was listed, and the mark of a retry `retry-parked` asked for, which a
    row keeps for as long as it fails (a parked row loses it)."""
    module = REPLAY_SOURCES.get(source.get("kind"))
    if module is None or not isinstance(candidate, dict):
        return record
    if not replay.failing(record) and record.get("memory") != MEMORY_PARKED:
        return record
    return replay.keep(
        record, candidate, module.replay_snapshot(source, candidate))


# A source kind that fully handles some of its items after fetch (no analysis,
# no capture by the normal pipeline). The processor is called as
# `process(routine, source, item, dry_run)` and returns the ledger record
# fields when it handled the item, or None to fall through.
SOURCE_PROCESSORS = {
    "mi": mi_source.process,
}


# --- candidate ownership and run loop --------------------------------------

def _scope(source):
    if source.get("kind") == "slack_mcp":
        return "Slack via connector"
    if source.get("kind") == "gmail_mcp":
        return "Gmail via connector"
    if source.get("kind") == "gchat" and source.get("all_spaces"):
        return "all active Google Chat conversations"
    if source.get("kind") == "slack" and source.get("active_conversations"):
        return "recently active Slack conversations"
    if source.get("kind") == "mila":
        return source.get("recordings_file") or "Mila recordings"
    if source.get("kind") == "zoom":
        return "Zoom meeting summaries"
    if source.get("kind") == "mi":
        return "MI meeting sessions"
    if source.get("kind") == "whisper":
        return source.get("transcriptions_dir") or "Whisper transcripts"
    if source.get("kind") == "whatsapp":
        return "WhatsApp forwarder spool"
    slack_channels = [
        channel
        for key in (
            "channels", "ada_channels", "direct_channels", "private_channels"
        )
        for channel in source.get(key, [])
    ]
    return (
        source.get("query")
        or ", ".join(slack_channels)
        or ", ".join(source.get("spaces", []))
        or "mentions"
    )


def _routing_id(candidate):
    """Stable ownership key, even when a chat candidate is version-aware."""
    raw = candidate.get("raw")
    if isinstance(raw, dict) and raw.get("source_id"):
        return raw["source_id"]
    if isinstance(raw, dict) and raw.get("thread_id"):
        # Gmail queries may match different messages in the same thread. For
        # example, a Privacy query can match an earlier counsel reply while a
        # general Inbox query returns a newer non-Privacy reply. Memory is
        # thread-anchored, so ownership must be thread-anchored too or the
        # fallback can race the specialized routine and create a duplicate
        # with the wrong prompt.
        return raw["thread_id"]
    return candidate["id"]


_SOURCE_DEFAULT_LIMITS = {
    "gmail": 20,
    "drive_docs": 50,
    "slack": 30,
    "slack_mcp": 0,
    "gmail_mcp": 0,
    "gchat": 50,
    "mila": 0,
    "whisper": 0,
    "zoom": 0,
    "mi": 0,
    "whatsapp": 0,
}


def _source_limit(source):
    return source.get(
        "max_results", _SOURCE_DEFAULT_LIMITS.get(source.get("kind"), 20)
    )


def _scope_list(source, key):
    """The string items of `source[key]` when it is a list or tuple (a missing
    key is the empty list); None when the value is anything else (a string
    would read as one scope per character, a number is not iterable), which
    callers read as "any scope"."""
    value = source.get(key, [])
    if not isinstance(value, (list, tuple)):
        return None
    return [item for item in value if isinstance(item, str)]


def _source_scopes(source):
    """Conservative static scopes used for overlap and failure isolation.

    A scope list that is not a list or tuple (a malformed config) is the
    wildcard, never read item by item."""
    kind = source.get("kind")
    if kind in {"gmail", "drive_docs"}:
        # Query intersection cannot be proven statically.
        return {(kind, "*")}
    if kind == "gchat":
        spaces = _scope_list(source, "spaces")
        if spaces is None:
            return {(kind, "*")}
        return {(kind, space) for space in spaces} or {(kind, "*")}
    if kind == "slack_mcp":
        if (
            source.get("include_mentions") or source.get("people")
            or source.get("save_reactions")
        ):
            return {(kind, "*")}
        channels = _scope_list(source, "channels")
        if channels is None:
            return {(kind, "*")}
        return {(kind, c) for c in channels} or {(kind, "*")}
    if kind == "slack":
        if source.get("include_mentions"):
            # A workspace-wide mention can originate in any channel.
            return {(kind, "*")}
        values = set()
        for key in (
            "channels", "ada_channels", "direct_channels", "private_channels"
        ):
            found = _scope_list(source, key)
            if found is None:
                return {(kind, "*")}
            values.update((kind, channel) for channel in found)
        return values or {(kind, "*")}
    return {(kind, "*")} if kind else {
        (known, "*") for known in config.VALID_SOURCE_KINDS
    }


def _scopes_overlap(left, right):
    return any(
        left_kind == right_kind
        and (left_scope == "*" or right_scope == "*" or left_scope == right_scope)
        for left_kind, left_scope in left
        for right_kind, right_scope in right
    )


def _candidate_scopes(source, candidate):
    """Narrow a listed chat candidate to its actual channel or space."""
    raw = candidate.get("raw")
    raw = raw if isinstance(raw, dict) else {}
    kind = source.get("kind")
    if kind in ("slack", "slack_mcp") and isinstance(raw.get("channel"), str):
        return {(kind, raw["channel"])}
    if kind == "gchat" and isinstance(raw.get("space"), str):
        return {(kind, raw["space"])}
    return _source_scopes(source)


def _safe_routing_rank(routine):
    """A conservative rank for malformed routines that failed validation."""
    routing = routine.get("routing")
    if not isinstance(routing, dict):
        return (0, 100)
    fallback = routing.get("fallback")
    priority = routing.get("priority", 100)
    if not isinstance(fallback, bool):
        fallback = False
    if not isinstance(priority, int) or isinstance(priority, bool):
        priority = 100
    return (1 if fallback else 0, priority)


def _failure(routine, source=None, known_ids=None, ownership_class="ordinary",
             scopes=None):
    return {
        "routine_id": str(routine.get("id", "?")),
        "rank": _safe_routing_rank(routine),
        "ownership_class": ownership_class,
        "scopes": scopes if scopes is not None else (
            _source_scopes(source) if isinstance(source, dict) else {
                (kind, "*") for kind in config.VALID_SOURCE_KINDS
            }),
        # An expanded ownership scan may fail after the routine's normal,
        # capped scan succeeded. Those normal ids are still proven claims.
        "known_ids": set(known_ids or ()),
    }


def _routine_failures(routine):
    """Turn an invalid routine into conservative ownership barriers.

    A routine that failed validation is never trusted to say what it owns:
    each declared source keeps its own scopes (a malformed `spaces` or
    `channels` is the wildcard of its kind, never read item by item), and
    anything odd about the routine makes it a barrier for every kind. This runs outside any
    other guard and on the scheduler's own path, so it never raises.
    """
    try:
        return _routine_failures_checked(routine)
    except Exception:  # noqa: BLE001 - a barrier must always be built
        return [_failure(routine)]


def holds_all_kinds(routine):
    """True when an invalid routine is a barrier for every source kind (its
    sources cannot be read), so no routine may capture until it is fixed."""
    everything = {(kind, "*") for kind in config.VALID_SOURCE_KINDS}
    covered = set()
    for failure in _routine_failures(routine):
        covered |= failure["scopes"]
    return everything <= covered


def _routine_failures_checked(routine):
    source_values = []
    unknown = False
    if "source" in routine:
        source_values.append(routine.get("source"))
    if "sources" in routine:
        values = routine.get("sources")
        if isinstance(values, (list, tuple)):
            source_values.extend(values)
        else:
            unknown = True

    failures = []
    for source in source_values:
        if not (
            isinstance(source, dict)
            and isinstance(source.get("kind"), str)
            and source.get("kind") in config.VALID_SOURCE_KINDS
        ):
            continue
        # The source's own scopes: a well-formed owner of one space must not
        # block a valid peer on another. A malformed container is already the
        # wildcard in `_source_scopes`.
        scopes = _source_scopes(source)
        failures.append(_failure(routine, source, scopes=scopes))
        if source.get("self_forwarded_chat_followups") is True:
            failures.append(
                _failure(
                    routine, source, ownership_class="gmail_followup",
                    scopes=scopes,
                )
            )
    if (
        unknown
        or not failures
        or any(not isinstance(source, dict) for source in source_values)
        or any(
            not (isinstance(source, dict)
                 and isinstance(source.get("kind"), str)
                 and source.get("kind") in config.VALID_SOURCE_KINDS)
            for source in source_values
        )
    ):
        failures.append(_failure(routine))
    return failures


def _ownership_limit(source, sources):
    """Largest processing cap among source blocks that may overlap."""
    scopes = _source_scopes(source)
    return max(
        (
            _source_limit(other)
            for other in sources
            if _scopes_overlap(scopes, _source_scopes(other))
        ),
        default=_source_limit(source),
    )


def _source_coverage_problem(source, candidates):
    """Why a successful listing still cannot prove the whole scope was read."""
    if source.get("kind") in ("slack_mcp", "gmail_mcp", "zoom", "mi", "whatsapp"):
        # These keep their own position (watermarks, or the WhatsApp spool
        # cursor), not a hold.
        return None
    if source.get("max_results") != 0:
        return f"bounded max_results={source.get('max_results')!r}"
    if (
        source.get("kind") == "gchat"
        and source.get("all_spaces") is True
        and source.get("max_per_space") != 0
    ):
        return (
            f"bounded max_per_space={source.get('max_per_space')!r}"
        )
    if source.get("kind") == "slack":
        capped_ada = sorted({
            candidate.get("raw", {}).get("channel")
            for candidate in candidates
            if (
                candidate.get("raw", {}).get("mode") == "ada_digest"
                and int(
                    candidate.get("raw", {})
                    .get("summary", {})
                    .get("message_count") or 0
                ) >= 100
            )
        } - {None})
        if capped_ada:
            return (
                "Ada 100-message cap reached for "
                + ", ".join(capped_ada)
            )
    return None


def _latest_memory_record(processed, source_id):
    """Newest ledger outcome for one stable memory source id, if any."""
    if processed is None:
        return None
    matching = [
        (entry.get("processed_at") or "", item_id, entry)
        for item_id, entry in processed.items()
        if source_id in (entry.get("memory_source_id"),
                         entry.get("memory_thread_source_id"))
    ]
    return max(matching, default=(None, None, None))[-1]


def _fixed_window_seconds(source):
    """Smallest non-cursor window a source relies on, or None for catch-up."""
    if source.get("catch_up") is True:
        if source.get("kind") == "slack" and source.get("active_conversations"):
            # Content reads are cursor-backed, but discovering which joined
            # conversations to read still depends on a fixed census window.
            return (
                float(source["active_conversations"].get("hours", 48))
                * 60 * 60
            )
        return None
    kind = source.get("kind")
    hours = float(source.get("hours", 26))
    if kind == "gchat":
        return hours * 60 * 60
    if kind != "slack":
        return None

    windows = []
    if any(source.get(key) for key in (
        "channels", "direct_channels", "private_channels"
    )):
        windows.append(hours * 60 * 60)
    default_days = max(1, min(90, math.ceil(hours / 24)))
    if source.get("ada_channels"):
        windows.append(int(source.get("ada_days", default_days)) * 24 * 60 * 60)
    if source.get("include_mentions"):
        windows.append(default_days * 24 * 60 * 60)
    return min(windows) if windows else None


def _collect_claims(routines, totals, source_kinds=None, routing_context=None,
                    source_overrides=None, source_coverage=None,
                    processed=None):
    """List candidates for the full routing context.

    Every enabled routine participates for source kinds used by the active
    routines, even when it is not due. Otherwise a daily fallback could steal
    an item from a domain routine whose four-hour cadence had not elapsed yet.
    Unrelated source kinds cannot claim the same ownership key, so querying them
    only adds latency and lets an irrelevant outage fail a targeted run.
    Candidate processing caps remain per source, but lower caps are expanded
    for ownership discovery so overflow items wait for their specific owner
    instead of leaking into a broader fallback.
    """
    source_kinds = set(source_kinds) if source_kinds is not None else None
    routing_context = routines if routing_context is None else routing_context
    source_overrides = source_overrides or {}
    source_coverage = {} if source_coverage is None else source_coverage
    claims = {}
    failures = []
    entries = [
        (routine, source_index, source)
        for routine in routines
        for source_index, source in enumerate(config.sources(routine))
        if source_kinds is None or source.get("kind") in source_kinds
    ]
    all_sources = [source for _, _, source in entries]
    # Mila only looks for an MI-only capture of a meeting when some enabled
    # routine has an mi source; otherwise there can be none.
    mi_enabled = any(
        routine.get("enabled", True)
        and any(isinstance(s, dict) and s.get("kind") == "mi"
                for s in config.sources(routine))
        for routine in routing_context
    )
    # The context holds routines that failed validation too (their barriers
    # are in `failures`): a malformed source must not end the run, so only
    # well-formed lists are read here, and what cannot be read adds nothing.
    context_sources = [
        source
        for routine in routing_context
        for source in config.sources(routine)
        if isinstance(source, dict)
        and (source_kinds is None
             or (isinstance(source.get("kind"), str)
                 and source.get("kind") in source_kinds))
    ]
    claimed_slack_channels = set()
    for source in context_sources:
        if source.get("kind") != "slack":
            continue
        try:
            claimed_slack_channels.update(
                slack_source.configured_channels(source))
        except Exception:  # noqa: BLE001 - a barrier covers this routine
            continue
    claimed_gchat_spaces = {
        space
        for source in context_sources
        if source.get("kind") == "gchat"
        for space in (_scope_list(source, "spaces") or [])
    }
    gmail_sources = {
        routine["id"]: [
            (index, source)
            for index, source in enumerate(config.sources(routine))
            if source.get("kind") == "gmail"
        ]
        for routine in routines
    }
    gmail_listed_ids = {routine["id"]: set() for routine in routines}

    for routine, source_index, source in entries:
        rid = routine["id"]
        kind = source["kind"]
        list_candidates, fetch = SOURCES[kind]
        override = source_overrides.get((rid, source_index))
        listing_source = dict(source, **override) if override else source
        if kind in ("slack_mcp", "gmail_mcp"):
            # Listing skips threads the ledger already holds, so the cap and
            # settle window apply to new work only.
            listing_source = dict(listing_source, _processed=processed)
        if kind == "whatsapp":
            # The ledger says when a chat-day was last captured, which
            # starts its quiet period and maximum wait afresh.
            listing_source = dict(listing_source, _processed=processed)
        if kind in ("zoom", "mi"):
            # The ledger settles a meeting; the store links transcripts.
            listing_source = dict(
                listing_source, _processed=processed,
                _memory_store=memory_sink.memory_cfg(routine).get("store"),
            )
        if kind == "slack" and source.get("include_mentions"):
            # Mentions are workspace-wide. Exclude every explicitly owned
            # channel, including channels owned by another routine whose digest
            # source id differs from the mention thread's source id.
            listing_source = dict(
                listing_source,
                _exclude_mention_channels=sorted(claimed_slack_channels),
            )
        if kind == "slack" and source.get("active_conversations"):
            # The census-fed general sweep is workspace-wide. Explicit domain
            # and specialized channels remain owned by their declared routine.
            listing_source = dict(
                listing_source,
                _exclude_channels=sorted(claimed_slack_channels),
            )
        if kind == "gchat" and source.get("all_spaces"):
            # A configured explicit space remains owned even while its domain
            # routine is disabled or not due. The broad fallback must not race
            # it now and create memories with the wrong prompt before that
            # routine is armed.
            listing_source = dict(
                listing_source,
                _exclude_spaces=sorted(claimed_gchat_spaces),
            )
        listing_specs = [{
            "label": kind,
            "listing_source": listing_source,
            "claim_source": (
                dict(source, _mi_enabled=True)
                if kind == "mila" and mi_enabled else source),
            "ownership_class": "ordinary",
            "expand_ownership": True,
        }]
        if (
            kind == "gmail"
            and source.get("self_forwarded_chat_followups") is True
        ):
            # Keep the normal Gmail sweep and the explicit Inbox queue as two
            # independent reads. A failure in either one must not erase the
            # successful candidates from the other.
            followup_listing = dict(
                listing_source,
                query=GMAIL_CHAT_FOLLOWUP_QUERY,
                max_results=0,
                _gmail_chat_followup_listing=True,
            )
            # This is an exact lifecycle queue, not another catch-up source.
            # Inheriting the broad Gmail queue or its cursor causes every
            # unread/starred thread to masquerade as an explicit Chat forward.
            for inherited in ("queue_query", "exclude_query", "_since"):
                followup_listing.pop(inherited, None)
            listing_specs = [
                {
                    "label": "gmail",
                    "listing_source": dict(
                        listing_source,
                        self_forwarded_chat_followups=False,
                    ),
                    "claim_source": dict(
                        source,
                        self_forwarded_chat_followups=False,
                    ),
                    "ownership_class": "ordinary",
                    "expand_ownership": True,
                },
                {
                    "label": "gmail follow-up queue",
                    "listing_source": followup_listing,
                    "claim_source": source,
                    "ownership_class": "gmail_followup",
                    "expand_ownership": False,
                },
            ]

        coverage_problems = []
        listed_routing_ids = set()
        for spec in listing_specs:
            spec_label = spec["label"]
            spec_source = spec["listing_source"]
            claim_source = spec["claim_source"]
            ownership_class = spec["ownership_class"]
            log(f"routine={rid} querying {spec_label}: {_scope(spec_source)}")
            try:
                candidates = _list_with_retry(
                    list_candidates, spec_source, rid, spec_label
                )
            except Exception as exc:
                coverage_problems.append(f"{spec_label} listing failed: {exc}")
                if isinstance(exc, claude_bridge.GUARD_STOPS):
                    log(f"routine={rid} source={spec_label} listing held: {exc}")
                else:
                    totals["errors"] += 1
                    log(f"routine={rid} source={spec_label} FATAL: {exc}")
                failures.append(
                    _failure(
                        routine, source,
                        ownership_class=ownership_class,
                    )
                )
                continue

            if ownership_class == "ordinary":
                problem = _source_coverage_problem(source, candidates)
                if problem:
                    coverage_problems.append(problem)
            log(
                f"routine={rid} source={spec_label} "
                f"{len(candidates)} item(s) matched"
            )
            normal_ids = {_routing_id(candidate) for candidate in candidates}
            listed_routing_ids.update(normal_ids)
            degraded = getattr(candidates, "degraded", None)
            if degraded:
                # The source listed what it could but part of its scope is
                # unread (a WhatsApp spool batch it cannot parse): an error
                # for status and alerts, and a barrier for lower-ranked
                # routines, while the listed items are still processed.
                totals["errors"] += 1
                coverage_problems.append(f"{spec_label} degraded: {degraded}")
                log(f"routine={rid} source={spec_label} ERROR degraded: {degraded}")
                failures.append(_failure(
                    routine, source, known_ids=normal_ids,
                    ownership_class=ownership_class,
                ))
            if getattr(candidates, "partial", False):
                # Some of this source's queries failed. Its listed threads are
                # fine, but a lower-ranked routine must not claim threads in
                # the scope it could not fully read.
                failures.append(_failure(
                    routine, source, known_ids=normal_ids,
                    ownership_class=ownership_class,
                ))
            if kind == "gmail":
                gmail_listed_ids[rid].update(normal_ids)

            discovery = []
            discovery_limit = _ownership_limit(source, all_sources)
            source_limit = _source_limit(source)
            if (
                spec["expand_ownership"]
                and source_limit
                and discovery_limit > source_limit
            ):
                expanded_source = dict(
                    spec_source, max_results=discovery_limit
                )
                log(
                    f"routine={rid} source={spec_label} expanding ownership "
                    f"scan to {discovery_limit}"
                )
                try:
                    discovery = _list_with_retry(
                        list_candidates, expanded_source, rid, spec_label
                    )
                except Exception as exc:
                    totals["errors"] += 1
                    log(
                        f"routine={rid} source={spec_label} ownership scan "
                        f"FATAL: {exc}"
                    )
                    failures.append(
                        _failure(
                            routine, source, known_ids=normal_ids,
                            ownership_class=ownership_class,
                        )
                    )

            candidates_with_budget = [
                # A deferred thread (settling or over the per-run cap) still
                # claims ownership so another routine cannot take it.
                (candidate, not (candidate.get("raw") or {}).get("_deferred"))
                for candidate in candidates
            ]
            candidates_with_budget.extend(
                (candidate, False)
                for candidate in discovery
                if _routing_id(candidate) not in normal_ids
            )
            for candidate, processable in candidates_with_budget:
                key = (kind, _routing_id(candidate))
                claims.setdefault(key, []).append({
                    "routine": routine,
                    "source": claim_source,
                    "source_index": source_index,
                    "candidate": candidate,
                    "fetch": fetch,
                    "processable": processable,
                })

        source_coverage[(rid, source_index)] = (
            "; ".join(dict.fromkeys(coverage_problems))
            if coverage_problems else None
        )

    # Query results are not a recovery mechanism: older daemon versions could
    # archive a Gmail thread even when its memory sink failed.  Re-open those
    # exact threads from the ledger and retry the sink without repeating Gmail
    # actions.  The same mechanism supports explicit operator overrides after
    # an item has fallen out of its original query.
    for routine in routines:
        rid = routine["id"]
        available = gmail_sources.get(rid) or []
        if not available:
            continue

        def replay_source_for(handler_id):
            if handler_id:
                for index, candidate_source in available:
                    if candidate_source.get("handler") == handler_id:
                        return index, candidate_source
            for index, candidate_source in available:
                if not candidate_source.get("handler"):
                    return index, candidate_source
            return available[0]

        requested = {}
        for source_id in (
            memory_sink.memory_cfg(routine)
            .get("operator_confirmed_source_ids")
            or []
        ):
            if not source_id.startswith("gmail:"):
                continue
            latest = _latest_memory_record(processed, source_id)
            already_complete = bool(
                latest
                and latest.get("memory") not in (
                    None, "skipped_not_worthy", MEMORY_PARKED)
                and "memory_error" not in latest
            )
            if already_complete:
                continue
            requested[source_id] = {
                "operator_confirmed": True,
                "handler_id": (latest or {}).get("handler_id"),
            }

        latest_by_source = {}
        for item_id, entry in processed.items() if processed is not None else []:
            if (
                entry.get("rule_id") != rid
                or entry.get("source_kind") != "gmail"
            ):
                continue
            managed_followup = (
                entry.get("gmail_manual_chat_followup") is True
            )
            source_id = (
                entry.get("gmail_canonical_memory_source_id")
                if managed_followup else None
            )
            if not source_id and managed_followup and entry.get("gmail_thread_id"):
                source_id = f"gmail:{entry['gmail_thread_id']}"
            source_id = (
                source_id
                or entry.get("memory_source_id")
                or entry.get("source_id")
            )
            if not isinstance(source_id, str) or not source_id.startswith("gmail:"):
                continue
            marker = (entry.get("processed_at") or "", item_id)
            if marker > latest_by_source.get(source_id, (("", ""), None))[0]:
                latest_by_source[source_id] = (marker, entry)
        for source_id, (_, entry) in latest_by_source.items():
            # A guard-held capture heals the same way as a failed one, and so
            # does a thread whose model call was stopped once (_analyze_stop):
            # it gets its second try even when the query lists it no more.
            if ("memory_error" not in entry and not entry.get("memory_held")
                    and "analyze_error" not in entry):
                continue
            replay = requested.setdefault(source_id, {})
            replay["memory_error"] = True
            replay.setdefault("handler_id", entry.get("handler_id"))
            if entry.get("gmail_manual_chat_followup") is True:
                replay["managed_followup"] = True
                replay["predecessor_entry_id"] = entry.get(
                    "gmail_followup_predecessor_entry_id"
                )

        replayed = 0
        for source_id, replay in requested.items():
            thread_id = source_id.split(":", 1)[1]
            if not thread_id or thread_id in gmail_listed_ids[rid]:
                continue
            source_index, source = replay_source_for(replay.get("handler_id"))
            raw = {
                "thread_id": thread_id,
                "_gmail_routed_thread": True,
            }
            title = "failed Gmail memory capture"
            if replay.get("operator_confirmed"):
                raw["_operator_confirmed_replay"] = True
                title = "operator-confirmed Gmail thread"
            if replay.get("memory_error"):
                raw["_memory_error_replay"] = True
            if replay.get("managed_followup"):
                raw["_gmail_chat_followup_candidate"] = True
                raw["_gmail_followup_replay"] = True
                if replay.get("predecessor_entry_id"):
                    raw["_gmail_followup_predecessor_entry_id"] = (
                        replay["predecessor_entry_id"]
                    )
            candidate = {"id": thread_id, "title": title, "raw": raw}
            replay_source = dict(source, read_thread=True, actions=[])
            if replay.get("managed_followup"):
                replay_source["self_forwarded_chat_followups"] = True
            claims.setdefault(("gmail", thread_id), []).append({
                "routine": routine,
                "source": replay_source,
                "source_index": source_index,
                "candidate": candidate,
                "fetch": SOURCES["gmail"][1],
                "processable": True,
            })
            replayed += 1
        if replayed:
            log(
                f"routine={rid} source=gmail added {replayed} durable replay "
                "candidate(s)"
            )
    return claims, failures


def _is_managed_followup_claim(claim):
    return (
        claim["source"].get("self_forwarded_chat_followups") is True
        and (claim["candidate"].get("raw") or {}).get(
            "_gmail_chat_followup_candidate"
        ) is True
    )


def _claim_source_id(claim):
    """Canonical source id available from a cheap, unfetched candidate."""
    raw = claim["candidate"].get("raw") or {}
    if raw.get("source_id"):
        return raw["source_id"]
    if claim["source"].get("kind") == "gmail" and raw.get("thread_id"):
        return f"gmail:{raw['thread_id']}"
    return None


def _gmail_followup_predecessor(processed, claim, existing=None):
    """Durable memory entry that an actionable Gmail follow-up succeeds.

    Gmail ledger identity is message-scoped while memory identity is
    thread-scoped.  Prefer a predecessor persisted by an earlier failed
    attempt, then find the newest ordinary memory record for the stable thread
    source id.  Managed rows are excluded so a retry never follows itself.
    """
    if existing is not None:
        persisted = existing.get("gmail_followup_predecessor_entry_id")
        if isinstance(persisted, str) and persisted.strip():
            return persisted.strip()
        if existing.get("gmail_manual_chat_followup") is not True:
            held = existing.get("memory_entry_id") \
                or existing.get("memory_duplicate_of")
            if held:
                return held
    candidate_predecessor = (
        (claim["candidate"].get("raw") or {}).get(
            "_gmail_followup_predecessor_entry_id"
        )
    )
    if (
        isinstance(candidate_predecessor, str)
        and candidate_predecessor.strip()
    ):
        return candidate_predecessor.strip()
    source_id = _claim_source_id(claim)
    if processed is None or not source_id:
        return None
    matching = [
        (entry.get("processed_at") or "", item_id,
         entry.get("memory_entry_id") or entry["memory_duplicate_of"])
        for item_id, entry in processed.items()
        if (
            source_id in (entry.get("memory_source_id"),
                          entry.get("memory_thread_source_id"))
            and entry.get("gmail_manual_chat_followup") is not True
            and (entry.get("memory_entry_id")
                 or entry.get("memory_duplicate_of"))
        )
    ]
    return max(matching, default=(None, None, None))[-1]


def _could_be_gmail_followup(claim):
    return (
        claim["source"].get("kind") == "gmail"
        and str(claim["candidate"].get("title") or "")
        .strip().casefold().startswith("fwd: chat")
    )


def _failure_blocks_claim(failure, claim, best_rank, managed):
    failure_class = failure.get("ownership_class", "ordinary")
    if managed:
        # Ordinary Gmail ownership is irrelevant once the explicit queue has
        # proved this item is a managed follow-up.
        return (
            failure_class == "gmail_followup"
            and failure["rank"] <= best_rank
        )
    if failure_class == "gmail_followup":
        # When queue discovery failed, never let an ordinary Gmail listing
        # ledger a potential self-forward first. Managed ownership outranks
        # ordinary ownership regardless of routine rank.
        return _could_be_gmail_followup(claim)
    return failure["rank"] <= best_rank


def _route_claims(claims, totals, failures=(), held_source_keys=None):
    """Choose exactly one routine for every source candidate.

    A specific routine always beats a fallback. Explicit lower priority wins
    within either class. Equal-ranked distinct owners are ambiguous and skipped
    rather than letting routine file order choose the extraction prompt.
    """
    owned = {}
    held_source_keys = (
        held_source_keys if held_source_keys is not None else set()
    )
    for (kind, item_id), candidates in claims.items():
        managed_followups = [
            claim for claim in candidates if _is_managed_followup_claim(claim)
        ]
        if managed_followups:
            # A self-forward is an explicit queue action, not merely another
            # copy of the underlying conversation. Its lifecycle-aware source
            # owns the Gmail item even if another source also matched it.
            candidates = managed_followups
        # Multiple source blocks in one routine may match the same item. That is
        # one owner, and declaration order is deterministic handler precedence.
        # Never replace an earlier ownership-only claim with a later broad
        # processable one: doing so would let a capped specialized query leak
        # overflow into the general prompt. The item waits for its first owner.
        by_routine = {}
        for claim in candidates:
            rid = claim["routine"]["id"]
            if rid not in by_routine:
                by_routine[rid] = claim
        unique = list(by_routine.values())
        best_rank = min(config.routing_rank(c["routine"]) for c in unique)
        winners = [
            c for c in unique if config.routing_rank(c["routine"]) == best_rank
        ]
        if len(winners) != 1:
            ids = ", ".join(sorted(c["routine"]["id"] for c in winners))
            totals["errors"] += 1
            totals["ambiguous"] += 1
            log(
                f"ownership ERROR source={kind} id={item_id}: equal-ranked "
                f"routines {ids}; skipped; set routing.priority on one of them "
                f"(lower wins)"
            )
            continue
        claim = winners[0]
        claimant_source_keys = {
            (candidate["routine"]["id"], candidate["source_index"])
            for candidate in candidates
        }
        blockers = {
            failure["routine_id"]
            for failure in failures
            if _failure_blocks_claim(
                failure, claim, best_rank, bool(managed_followups)
            )
            and item_id not in failure["known_ids"]
            and _scopes_overlap(
                failure["scopes"],
                _candidate_scopes(claim["source"], claim["candidate"]),
            )
        }
        if blockers:
            # The fallback correctly refuses to steal this item, but its
            # successful listing must not advance past it. Hold every claimant
            # cursor until the failed higher-priority owner recovers.
            held_source_keys.update(claimant_source_keys)
            ids = ", ".join(sorted(blockers))
            log(
                f"ownership blocked source={kind} id={item_id}: "
                f"candidate listing failed for {ids}"
            )
            continue
        if not claim.get("processable", True):
            deferred = (claim["candidate"].get("raw") or {}).get("_deferred")
            log(
                f"ownership held source={kind} id={item_id}: "
                + (
                    "deferred (settling or over the per-run cap) by "
                    f"{claim['routine']['id']}" if deferred
                    else f"owner {claim['routine']['id']} reached its "
                         "processing cap"
                )
            )
            continue
        if kind == "gmail" and len(candidates) > 1:
            # Different Gmail queries can match different messages from the
            # same thread. Keep the winning routine and prompt, but make fetch
            # resolve the actual newest message and render the bounded thread.
            # This also makes message-scoped actions target the current reply.
            # Multiple source blocks inside one routine need the same treatment
            # as claims from separate routines.
            claim = dict(claim)
            candidate = dict(claim["candidate"])
            raw = dict(candidate.get("raw") or {})
            raw["_gmail_routed_thread"] = True
            candidate["raw"] = raw
            claim["candidate"] = candidate
        # Cursor safety follows the item, not only its selected owner. Every
        # source that listed this ownership key stays behind it until the
        # winning prompt and sinks complete successfully.
        claim["_claimant_source_keys"] = claimant_source_keys
        owned.setdefault(claim["routine"]["id"], []).append(claim)
    return owned


def _run_owned(routine, claims, processed, label_catalog, dry_run, totals,
               lock=None, catalog=None, base_dir=None, shared_circuit=None):
    rid = routine["id"]
    person_resolver.new_run()
    shared_circuit = {} if shared_circuit is None else shared_circuit
    # Opened by one connector's expired sign-in: stops this routine only.
    own_circuit = {}
    failed_source_keys = set()
    circuit_reported = False

    def hold_claim(claim):
        if (
            claim["source"].get("kind") == "slack_mcp"
            and slack_mcp.note_failure(claim["candidate"])
        ) or (
            claim["source"].get("kind") == "gmail_mcp"
            and gmail_mcp.note_failure(claim["candidate"])
        ):
            # Hold only the queries that found this thread, at its timestamp.
            return
        keys = claim.get("_claimant_source_keys")
        if keys:
            failed_source_keys.update(keys)
        else:
            failed_source_keys.add((rid, claim["source_index"]))

    log(f"routine={rid} {len(claims)} owned item(s)")
    new = 0
    for claim in claims:
        effective = config.routine_for_source(routine, claim["source"])
        handler_id = effective.get("_handler_id")
        if handler_id:
            log(
                f"routine={rid} deterministic handler={handler_id} "
                f"source={claim['source'].get('kind')}"
            )
        candidate = claim["candidate"]
        prefetched_item = None
        if (
            claim["source"].get("kind") == "gmail"
            and (candidate.get("raw") or {}).get("_gmail_routed_thread") is True
        ):
            try:
                prefetched_item = claim["fetch"](
                    effective, claim["source"], candidate
                )
            except Exception as exc:
                totals["errors"] += 1
                hold_claim(claim)
                log(f"routine={rid} ERROR id={candidate['id']}: {exc}")
                continue
            candidate = dict(
                candidate,
                id=prefetched_item["id"],
                title=prefetched_item.get("title", candidate.get("title", "")),
            )
            claim = dict(claim, candidate=candidate)
        existing = processed.get(candidate["id"])
        managed_followup_claim = _is_managed_followup_claim(claim)
        followup_predecessor = (
            _gmail_followup_predecessor(processed, claim, existing)
            if managed_followup_claim
            else None
        )
        upgrade_followup = (
            existing is not None
            and _is_managed_followup_claim(claim)
            and existing.get("gmail_manual_chat_followup") is not True
        )
        upgrade_operator_confirmation = (
            existing is not None
            and existing.get("memory") in ("skipped_not_worthy", MEMORY_PARKED)
            and memory_sink.is_operator_confirmed_source_id(
                effective,
                (
                    memory_sink.source_id_for(prefetched_item)
                    if prefetched_item is not None
                    else _claim_source_id(claim)
                ),
            )
        )
        # A sink failure is never a completed item.  This applies equally to
        # bounded Gmail queries and catch-up connectors: otherwise Gmail can
        # be mutated while its durable memory is missing, and the ledger then
        # prevents the sink from ever being retried.
        retry_memory = (
            existing is not None
            and ("memory_error" in existing or existing.get("memory_held"))
        )
        # An analyze call the CLI stopped on its limit: one more try, then
        # the candidate is parked (see _analyze_stop).
        retry_analyze = (
            existing is not None
            and "analyze_error" in existing
        )
        retry_expansion = (
            existing is not None
            and "expand_fallback" in existing
        )
        retry_calendar = (
            existing is not None
            and claim["source"].get("kind") in TRANSCRIPT_SOURCES
            and existing.get("calendar_match_rejected") is True
            and not existing.get("calendar_match_final")
        )
        if (
            existing is not None
            and not retry_memory
            and not retry_analyze
            and not retry_expansion
            and not retry_calendar
            and not upgrade_followup
            and not upgrade_operator_confirmation
        ):
            totals["skipped"] += 1
            continue
        stop = claude_bridge.scope_stop()
        if stop is not None and not dry_run:
            hold_claim(claim)
            totals["skipped"] += 1
            if not circuit_reported:
                log(
                    f"routine={rid} stopped by guard ({stop}); "
                    "holding remaining candidates"
                )
                circuit_reported = True
            continue
        if (shared_circuit or own_circuit) and not dry_run:
            hold_claim(claim)
            totals["skipped"] += 1
            if not circuit_reported:
                log(
                    f"routine={rid} dependency circuit open after: "
                    f"{(shared_circuit or own_circuit)['error']}; "
                    "deferring remaining candidates"
                )
                circuit_reported = True
            continue
        if upgrade_followup:
            log(
                f"routine={rid} upgrading id={candidate['id']} to managed "
                "Gmail follow-up lifecycle"
            )
        elif upgrade_operator_confirmation:
            log(
                f"routine={rid} replaying id={candidate['id']} after "
                "explicit memory confirmation"
            )
        elif retry_memory:
            log(
                f"routine={rid} retrying id={candidate['id']} after memory error"
            )
        elif retry_analyze:
            log(
                f"routine={rid} retrying id={candidate['id']} after a "
                "stopped model call"
            )
        elif retry_expansion:
            log(
                f"routine={rid} retrying id={candidate['id']} after "
                "incomplete source expansion"
            )
        elif retry_calendar:
            log(
                f"routine={rid} retrying id={candidate['id']} after "
                "inconclusive Calendar match"
            )
        new += 1
        totals["matched"] += 1
        if lock:
            # Cheap per-item guard: if the lock file vanished we may no longer
            # be the only run, and continuing risks double-processing.
            lock.check()
        try:
            errors_before = totals["errors"]
            outcome_record = _process(
                effective, claim["source"], candidate, claim["fetch"], processed,
                label_catalog, dry_run, totals, catalog, base_dir,
                prefetched_item,
                followup_predecessor_entry_id=followup_predecessor,
                managed_followup_claim=managed_followup_claim,
            )
            if totals["errors"] > errors_before:
                if claude_bridge.scope_stop() is not None:
                    # Stopped by a cap or the pause switch, not a failure.
                    totals["errors"] = errors_before
                    totals["skipped"] += 1
                hold_claim(claim)
            if (
                isinstance(outcome_record, dict)
                and outcome_record.get("memory_error")
                and _is_shared_dependency_failure(outcome_record["memory_error"])
            ):
                (own_circuit if _is_connector_auth_failure(
                    outcome_record["memory_error"]) else shared_circuit
                 )["error"] = outcome_record["memory_error"]
            if isinstance(outcome_record, dict) and outcome_record.get("memory_held"):
                hold_claim(claim)
                totals["skipped"] += 1
            elif (
                isinstance(outcome_record, dict)
                and outcome_record.get("memory") == "skipped_trivial"
            ):
                pass  # counted as totals["trivial"], not as processed
            else:
                totals["processed"] += 1
            if claim["source"].get("kind") == "gmail_mcp" and not dry_run:
                try:
                    # Opt-in follow-ups: remember the captured thread so a
                    # later reply (which does not carry the label) is found.
                    gmail_mcp.record_followup(
                        processed, claim["source"], candidate)
                except Exception as exc:  # never fail the capture over it
                    thread = (candidate.get("raw") or {}).get("thread_id")
                    log(f"routine={rid} gmail_mcp followups WARN: thread "
                        f"{thread} not watched ({type(exc).__name__})")
                try:
                    # Queued only when the ledger shows a confirmed memory
                    # write; written before the batch session, so a crash
                    # leaves a pending entry the next run retries.
                    gmail_mcp.queue_post_capture(
                        processed, claim["source_index"], claim["source"],
                        candidate,
                    )
                except Exception as exc:  # never fail the capture over it
                    thread = (candidate.get("raw") or {}).get("thread_id")
                    log(f"routine={rid} gmail_mcp post_capture WARN: not "
                        f"queued for thread {thread} ({type(exc).__name__}); "
                        "archive it by hand")
        except state.AlreadyRunning:
            raise
        except gmail_mcp.SenderUnverified as exc:
            # Recorded as done: external mail is skipped, not an error, and
            # must not hold the cursor, so no hold_claim here.
            totals["skipped"] += 1
            log(f"routine={rid} skipped id={candidate['id']}: {exc}")
        except Exception as exc:  # per-item failures are isolated
            hold_claim(claim)
            if (
                isinstance(exc, claude_bridge.GUARD_STOPS)
                or claude_bridge.scope_stop() is not None
            ):
                totals["skipped"] += 1
                log(f"routine={rid} held id={candidate['id']}: {exc}")
                continue
            totals["errors"] += 1
            log(f"routine={rid} ERROR id={candidate['id']}: {exc}")
            if _is_shared_dependency_failure(exc):
                (own_circuit if _is_connector_auth_failure(exc)
                 else shared_circuit)["error"] = str(exc)[:300]
            transcript_module = TRANSCRIPT_SOURCES.get(
                claim["source"].get("kind")
            )
            if (
                transcript_module is not None
                and not dry_run
                and base_dir is not None
            ):
                try:
                    transcript_module.write_receipt(
                        base_dir, "failed",
                        transcript_module.error_receipt_item(candidate),
                        {
                            "failure_kind": "transient-error",
                            "error": str(exc)[:500],
                        },
                    )
                except Exception as receipt_exc:
                    # Receipts are observability, not a reason to let one item
                    # escape its isolation boundary and abort every routine.
                    log(
                        f"routine={rid} receipt ERROR id={candidate['id']}: "
                        f"{receipt_exc}"
                    )
    if new == 0:
        log(f"routine={rid} no new matches")
    try:
        # Opt-in archive/unstar of threads captured this run plus pending
        # retries; a no-op (no session) unless a source sets post_capture.
        gmail_mcp.run_post_capture(
            rid, config.sources(routine), processed, dry_run)
    except Exception as exc:  # never a run failure
        log(f"routine={rid} gmail_mcp post_capture WARN: {type(exc).__name__}")
    try:
        person_briefs.process(routine, base_dir, dry_run)
    except Exception as exc:  # briefs are best effort, never a run failure
        log(f"routine={rid} person-briefs WARN: {exc}")
    return failed_source_keys


SLACK_KINDS = ("slack", "slack_mcp")
_SLACK_CHANNEL_RE = re.compile(r"[A-Za-z0-9]+")


def _slack_channel_of(item):
    """The Slack conversation id of an item: its `slack_channel`, else the
    channel in its `slack:<channel>:...` source id. None when neither is a
    plain id (a prefix built from anything else could match too much)."""
    channel = (item.get("frontmatter") or {}).get("slack_channel")
    if not isinstance(channel, str):
        parts = str(item.get("source_id") or "").split(":")
        channel = parts[1] if len(parts) > 2 and parts[0] == "slack" else None
    return channel if isinstance(channel, str) \
        and _SLACK_CHANNEL_RE.fullmatch(channel) else None


def _attach_open_slack_items(routine, item):
    """Offer a Slack item the open todos and pending decisions already in
    memory from the same conversation (source ids `slack:<channel>:`), so the
    extraction can tell that it restates one of them (`duplicate_of`).

    The list is a separate key from `related_memory_entries`: the first-pass
    summary and `follows` (which can close a todo) are not affected.
    Enrichment only: any lookup failure leaves the item unchanged.
    """
    cfg = memory_sink.memory_cfg(routine)
    channel = _slack_channel_of(item)
    if not cfg or not channel:
        return
    try:
        open_items = memory_sink.recent_entries_for_prefix(
            cfg["store"], f"slack:{channel}:",
            exclude_source_id=item.get("source_id"), open_only=True,
            skip_tag=memory_sink.personal.personal_tag(cfg),
        )
    except Exception as exc:
        log(
            f"routine={routine['id']} WARN open-item lookup failed "
            f"for slack:{channel}: {exc}"
        )
        return
    if open_items:
        item.setdefault("frontmatter", {})[
            memory_sink.RELATED_OPEN_KEY] = open_items
        log(
            f"routine={routine['id']} id={item['id']} offered "
            f"{len(open_items)} open item(s) from slack:{channel}"
        )


def _attach_related_memories(routine, source, item):
    """Give Chat items their conversation's recent durable memories as context.

    Without this, a terse acknowledgement ("done") is judged in isolation and
    discarded, losing the state transition of an already-captured request.
    Enrichment only: any lookup failure leaves the item unchanged.
    """
    kind = source.get("kind")
    if kind in SLACK_KINDS:
        _attach_open_slack_items(routine, item)
        return
    if kind not in ("gchat", "whatsapp"):
        return
    cfg = memory_sink.memory_cfg(routine)
    if kind == "whatsapp":
        # Earlier days of the same chat (opaque chat reference, no name).
        space = (item.get("frontmatter") or {}).get("whatsapp_chat_ref")
        prefix = f"whatsapp:{space}:"
    else:
        space = (item.get("frontmatter") or {}).get("gchat_space")
        prefix = f"gchat:{str(space).split('/')[-1]}:"
    if not cfg or not space:
        return
    try:
        related = memory_sink.recent_entries_for_prefix(
            cfg["store"], prefix, exclude_source_id=item.get("source_id"),
        )
    except Exception as exc:
        log(
            f"routine={routine['id']} WARN related-memory lookup failed "
            f"for {space}: {exc}"
        )
        return
    if related:
        item.setdefault("frontmatter", {})["related_memory_entries"] = related
        log(
            f"routine={routine['id']} id={item['id']} attached "
            f"{len(related)} related memory entr"
            f"{'y' if len(related) == 1 else 'ies'} for {space}"
        )


def _trivial_verdict(routine, item):
    """Reason string when the item is chat small talk to skip, else None."""
    cfg = config.analyze_cfg(routine)
    if cfg.get("skip_trivial") is not True:
        return None
    # Only memory-only routines: a configured vault note would be lost, and an
    # owner-confirmed source must always be replayed.
    if routine.get("output") or not memory_sink.memory_cfg(routine):
        return None
    if memory_sink.is_operator_confirmed(routine, item):
        return None
    if memory_sink.is_saved_request(item.get("frontmatter")):
        # The owner asked to save this item: never small talk.
        return None
    max_chars = cfg.get("trivial_max_chars")
    if type(max_chars) is not int or max_chars < 1:
        max_chars = triviality.DEFAULT_MAX_CHARS
    extra = cfg.get("trivial_extra_words")
    trivial, reason = triviality.assess(
        item, max_chars, extra if isinstance(extra, list) else ()
    )
    return reason if trivial else None


def _local_triage_verdict(routine, item):
    """Local-model verdict dict for a chat item, else None (not applicable).

    Same eligibility as `_trivial_verdict`: memory-only routine, chat source,
    not operator-confirmed. Protected items come back as `{"protected": why}`
    without the model being consulted.
    """
    cfg = local_triage.settings(config.analyze_cfg(routine))
    if cfg is None or not triviality.is_chat_kind(item.get("source_kind")):
        return None
    if routine.get("output") or not memory_sink.memory_cfg(routine):
        return None
    if memory_sink.is_operator_confirmed(routine, item):
        return None
    max_chars = config.analyze_cfg(routine).get("trivial_max_chars")
    if type(max_chars) is not int or max_chars < 1:
        max_chars = triviality.DEFAULT_MAX_CHARS
    verdict = local_triage.triage(
        item, cfg, borderline=triviality.is_borderline(item, max_chars)
    )
    if verdict.get("protected"):
        log(f"routine={routine['id']} id={item['id']} local triage: protected")
    else:
        log(
            f"routine={routine['id']} id={item['id']} local triage "
            f"mode={cfg['mode']} label={verdict['label']} "
            f"confidence={verdict['confidence']}"
            f"{' (failed open)' if verdict.get('failed') else ''}"
        )
    return verdict


def _process(routine, source, candidate, fetch, processed, label_catalog,
             dry_run, totals, catalog=None, base_dir=None,
             prefetched_item=None, followup_predecessor_entry_id=None,
             managed_followup_claim=False):
    rid = routine["id"]
    handler_id = routine.get("_handler_id")
    action_list = config.source_actions(routine, source)
    handler_note = f" handler={handler_id}" if handler_id else ""
    log(
        f"routine={rid}{handler_note} new match id={candidate['id']} "
        f"title={candidate['title']!r}"
    )

    item = (
        prefetched_item
        if prefetched_item is not None
        else fetch(routine, source, candidate)
    )
    if followup_predecessor_entry_id or managed_followup_claim:
        item = dict(item)
        meta = dict(item.get("frontmatter") or {})
        if followup_predecessor_entry_id:
            meta["gmail_followup_predecessor_entry_id"] = (
                followup_predecessor_entry_id
            )
        if managed_followup_claim:
            meta.update({
                "gmail_manual_chat_followup": True,
                "gmail_chat_followup_managed": True,
                "gmail_chat_followup_active": True,
            })
            meta.setdefault(
                "gmail_thread_id",
                (candidate.get("raw") or {}).get("thread_id"),
            )
        item["frontmatter"] = meta
    meta = item.get("frontmatter") or {}
    item.setdefault("source_kind", source["kind"])
    processor = SOURCE_PROCESSORS.get(source["kind"])
    if processor is not None:
        handled = processor(routine, source, item, dry_run)
        if handled is not None:
            if dry_run:
                return None
            record = {
                "rule_id": rid,
                "source_kind": source["kind"],
                "source_id": item.get("source_id"),
                "processed_at": utc_now_iso(),
                **handled,
            }
            if record.get("memory_entry_id"):
                # Only a write looks like a capture to ledger readers.
                record["memory_source_id"] = item.get("source_id")
            if handler_id:
                record["handler_id"] = handler_id
            if record.get("memory_error"):
                # Recorded unresolved, so the next run retries it.
                totals["errors"] += 1
                log(f"routine={rid} memory ERROR: {record['memory_error']}")
                processed.record(item["id"], record)
            else:
                processed.record_resolving(
                    item["id"], record, item.get("source_id"))
            return record
    static = _static_label(routine, item) if source["kind"] == "gmail" else None

    transcript_module = TRANSCRIPT_SOURCES.get(source["kind"])
    skip_trivial = _trivial_verdict(routine, item)
    if dry_run and skip_trivial:
        log(f"routine={rid} [dry-run] would skip as trivial: {skip_trivial}")
        return None
    if skip_trivial:
        record = {
            "rule_id": rid,
            "source_kind": source["kind"],
            "source_id": item.get("source_id"),
            "processed_at": utc_now_iso(),
            "output_file": None,
            "memory": "skipped_trivial",
            "trivial_reason": skip_trivial,
        }
        memory_source_id = memory_sink.source_id_for(item)
        if memory_source_id:
            record["memory_source_id"] = memory_source_id
        if handler_id:
            record["handler_id"] = handler_id
        processed.record_resolving(
            item["id"], record, memory_source_id or item.get("source_id")
        )
        totals["trivial"] = totals.get("trivial", 0) + 1
        log(
            f"routine={rid} id={item['id']} skipped as trivial "
            f"({skip_trivial}); no model call"
        )
        return record
    if dry_run:
        if transcript_module is not None:
            log(
                f"routine={rid} [dry-run] "
                f"{transcript_module.dry_run_description(item)}"
            )
        dry_label = (
            static
            or ("<llm-chosen>" if routine["analyze"].get("pick_label") else None)
        )
        desc = ", ".join(
            actions.describe(action, dry_label) for action in action_list
        ) or "none"
        log(f"routine={rid} [dry-run] would analyze {len(item['body'])} chars via "
            f"provider={routine['analyze']['provider']} model={routine['analyze']['model']}")
        if routine.get("output"):
            log(f"routine={rid} [dry-run] would write {notes.target_path(routine, item)}")
        if memory_sink.memory_cfg(routine):
            memory_sink.capture(routine, item, "<summary>", dry_run=True)
        log(f"routine={rid} [dry-run] would apply: {desc}")
        return None

    calendar_match = None
    if transcript_module is not None:
        prime = getattr(transcript_module, "prime", None)
        if prime is not None:
            prime(processed.items())
        accepted, calendar_match = transcript_module.match_calendar(
            routine, source, item
        )
        if not accepted and calendar_match.get("duplicate_of"):
            # Another overlapping recording already supplies this meeting's
            # memory; ledger this one as a duplicate without any analysis.
            # An MI-only entry of the same event (`merge_into`) gets this
            # recording folded into it instead (one model call, see
            # mila_source.merge_into_primary); the ledger row also marks the
            # event merged. A failure raises: the recording is retried.
            merged = {}
            merge_hook = getattr(transcript_module, "merge_into_primary", None)
            if calendar_match.get("merge_into") and merge_hook is not None:
                merged = merge_hook(
                    routine, source, item, calendar_match, base_dir) or {}
            record = {
                "rule_id": rid,
                "source_kind": source["kind"],
                "source_id": item["source_id"],
                "processed_at": utc_now_iso(),
                "duplicate_of": calendar_match["duplicate_of"],
                "calendar_event_id": calendar_match["event_id"],
                **merged,
            }
            if handler_id:
                record["handler_id"] = handler_id
            if base_dir is not None:
                transcript_module.write_receipt(
                    base_dir, "processed", item,
                    {
                        "duplicate_of": calendar_match["duplicate_of"],
                        "calendar_event_id": calendar_match["event_id"],
                        **({"meeting_merged": merged["meeting_merged"]}
                           if merged.get("meeting_merged") else {}),
                    },
                )
            processed.record_resolving(
                item["id"], record, item["source_id"]
            )
            if merged.get("meeting_merged"):
                log(
                    f"routine={rid} id={item['id']} folded into "
                    f"{merged['meeting_merged']} "
                    f"(section {merged.get('merge_section')})"
                )
            else:
                log(
                    f"routine={rid} id={item['id']} duplicate of "
                    f"{calendar_match['duplicate_of']}; not analyzed"
                )
            return record
        if not accepted and calendar_match.get("held"):
            # The primary capture of this meeting is still in flight; save
            # nothing so this copy is decided after the primary is settled.
            log(
                f"routine={rid} id={item['id']} held: waiting for "
                f"{calendar_match['waiting_for']} to be saved"
            )
            return {"memory_held": True, "calendar_hold": True}
        if not accepted:
            attempts = int(
                (processed.get(item["id"]) or {}).get(
                    "calendar_match_attempts", 0
                )
            )
            final = False
            if not calendar_match.get("retry"):
                attempts += 1
                checker = getattr(transcript_module, "match_is_final", None)
                final = bool(
                    checker and checker(source, item, calendar_match, attempts)
                )
            record = {
                "rule_id": rid,
                "source_kind": source["kind"],
                "source_id": item["source_id"],
                "processed_at": utc_now_iso(),
                "calendar_match_rejected": True,
                "calendar_match_attempts": attempts,
                "calendar_match": calendar_match,
            }
            if final:
                record["calendar_match_final"] = True
            if handler_id:
                record["handler_id"] = handler_id
            if base_dir is not None:
                transcript_module.write_receipt(
                    base_dir, "failed", item,
                    {
                        "failure_kind": "calendar-match",
                        "calendar_match": calendar_match,
                        "final": final,
                    },
                )
            processed.record(item["id"], record)
            log(
                f"routine={rid} id={item['id']} not captured: "
                f"Calendar match confidence={calendar_match['confidence']} "
                f"reason={calendar_match['reason']}"
            )
            return
        log(
            f"routine={rid} id={item['id']} Calendar match accepted "
            f"event={calendar_match['event_id']}"
        )

    triage_verdict = _local_triage_verdict(routine, item)
    if triage_verdict and triage_verdict.get("skip"):
        reason = f"local-triage:{triage_verdict['label']}"
        record = {
            "rule_id": rid,
            "source_kind": source["kind"],
            "source_id": item.get("source_id"),
            "processed_at": utc_now_iso(),
            "output_file": None,
            "memory": "skipped_trivial",
            "trivial_reason": reason,
            "local_triage": local_triage.ledger_field(triage_verdict),
        }
        memory_source_id = memory_sink.source_id_for(item)
        if memory_source_id:
            record["memory_source_id"] = memory_source_id
        if handler_id:
            record["handler_id"] = handler_id
        processed.record_resolving(
            item["id"], record, memory_source_id or item.get("source_id")
        )
        totals["trivial"] = totals.get("trivial", 0) + 1
        log(f"routine={rid} id={item['id']} skipped ({reason}); no paid call")
        return record

    _attach_related_memories(routine, source, item)
    prompt = llm.build_prompt(routine, item, label_catalog)
    try:
        content = llm.analyze(routine, prompt)
    except claude_bridge.BridgeLimitStop as exc:
        if processed is None:
            raise
        return _analyze_stop(
            routine, source, item, processed, exc, totals, handler_id,
            candidate)
    _RUN_ANALYZE_OK.add((rid, _analyze_profile(routine)))
    summary, label = llm.split_label(content, label_catalog)
    if static:
        # A configured label still goes through the catalog so a typo in the YAML
        # fails loudly here rather than creating a stray Gmail label.
        label = _validated_label(static, label_catalog, rid, catalog)
        log(f"routine={rid} id={item['id']} label={label!r} (from config)")
    elif routine["analyze"].get("pick_label"):
        log(f"routine={rid} id={item['id']} label={label!r}")

    path = None
    if routine.get("output"):
        path = notes.write(routine, item, summary, label)
        log(f"routine={rid} wrote {path}")

    record = {
        "rule_id": rid,
        "source_kind": source["kind"],
        "source_id": item.get("source_id"),
        "processed_at": utc_now_iso(),
        "output_file": str(path) if path else None,
        "gmail_label_applied": label,
    }
    if handler_id:
        record["handler_id"] = handler_id
    if triage_verdict:
        record["local_triage"] = local_triage.ledger_field(triage_verdict)
    if transcript_module is not None and meta.get("calendar_event_id"):
        # Lets a later run recognise a second capture of the same meeting.
        record.update({
            "calendar_event_id": meta["calendar_event_id"],
            "recording_start": meta.get("mila_recording_start"),
            "recording_end": meta.get("mila_recording_end"),
            "duration_seconds": meta.get("mila_duration_seconds"),
        })
    canonical_memory_source_id = memory_sink.source_id_for(item)
    active_followup = (
        meta.get("gmail_chat_followup_managed") is True
        and meta.get("gmail_chat_followup_active") is True
    )
    memory_source_id = (
        memory_sink.followup_source_id_for(item)
        if active_followup else canonical_memory_source_id
    )
    if memory_source_id:
        record["memory_source_id"] = memory_source_id
    meta = item.get("frontmatter") or {}
    operator_confirmed = memory_sink.is_operator_confirmed(routine, item)
    if operator_confirmed:
        record["memory_operator_confirmed"] = True
    if meta.get("slack_saved") is True:
        record["memory_saved_by_reaction"] = True
        # How far the saved capture read: ordinary hits up to here are covered.
        record["saved_covered_ts"] = meta.get("slack_latest_ts")
    if (
        meta.get("gmail_chat_followup_managed") is True
        and meta.get("gmail_chat_followup_active") is True
    ):
        record.update({
            "gmail_manual_chat_followup": True,
            "gmail_followup_open": True,
            "gmail_followup_title": item.get("title", ""),
            "gmail_thread_id": meta.get("gmail_thread_id"),
        })
        if canonical_memory_source_id:
            record["gmail_canonical_memory_source_id"] = (
                canonical_memory_source_id
            )
        predecessor = meta.get("gmail_followup_predecessor_entry_id")
        if isinstance(predecessor, str) and predecessor.strip():
            record["gmail_followup_predecessor_entry_id"] = (
                predecessor.strip()
            )

    # Memory sink runs after the vault note: the note is the expensive half and
    # the memory add is idempotent by source id, so a crash between the two is
    # healed by the next run re-capturing into the same entry.
    memory_failed = False
    if memory_sink.memory_cfg(routine):
        try:
            forced = memory_sink.forced_summary_count()
            try:
                outcome = memory_sink.capture(routine, item, summary)
            finally:
                if memory_sink.forced_summary_count() != forced:
                    # The one model call of a capture whose stop is raised
                    # out of it came back: its limit is workable, whatever
                    # became of the capture after it.
                    _RUN_SINK_OK.add((rid, _sink_profile(routine)))
            if outcome:
                record.update(outcome)
                try:
                    person_briefs.enqueue(
                        routine, item, outcome, source.get("kind"),
                        base_dir, dry_run,
                    )
                except Exception as exc:  # never fail a capture over a brief
                    log(f"routine={rid} person-briefs WARN enqueue: {exc}")
                if outcome.get("memory") == "skipped_extract_failed":
                    totals["extract_failed"] = totals.get("extract_failed", 0) + 1
            if (
                meta.get("gmail_chat_followup_managed") is True
                and meta.get("gmail_chat_followup_active") is True
                and (outcome or {}).get("memory") == "skipped_not_worthy"
            ):
                raise RuntimeError(
                    "an active self-forwarded Chat follow-up was rejected "
                    "as not memory-worthy"
                )
        except claude_bridge.GUARD_STOPS as exc:
            # A cap or the pause switch interrupted the capture: not a failure.
            # Tag it so the next run retries it; withhold Gmail actions.
            record["memory_held"] = True
            # A hold is not a failure, but it replaces the record: keep the
            # failures already counted for this candidate version.
            _keep_attempts(
                record, _prior_memory_attempts(processed, item["id"]))
            # ... and the stops no run has counted or judged yet.
            _keep_sink_stops(record, _prior_sink_stops(processed, item["id"]))
            memory_failed = True
            log(f"routine={rid} memory capture held: {exc}")
        except Exception as exc:
            tally, park_reason = _memory_failure(
                routine, processed, item["id"], exc)
            attempts = tally.get("stops") or tally["count"]
            if park_reason:
                _park_record(
                    record, park_reason, attempts, tally["first"], exc)
            else:
                record["memory_error"] = str(exc)[:300]
                _keep_attempts(record, tally)
                _keep_sink_stops(record, tally.get("sink_stops")
                                 or _prior_sink_stops(processed, item["id"]))
            memory_failed = True
            totals["errors"] += 1
            log(f"routine={rid} memory ERROR: {exc}")
            if park_reason:
                log(
                    f"routine={rid} memory PARKED id={item['id']} "
                    f"({park_reason}, {attempts} attempt"
                    f"{'' if attempts == 1 else 's'}); not retried"
                )
            if action_list:
                log(
                    f"routine={rid} id={item['id']} withholding Gmail actions "
                    "until memory capture succeeds"
                )
    if item.get("expand_fallback"):
        # Queryable: `grep expand_fallback state/processed.json` lists every
        # item summarized from a stub, so they can be deleted and re-run once
        # the underlying document shows up.
        record["expand_fallback"] = item["expand_fallback"]
        totals["fallbacks"] += 1
        if action_list:
            log(
                f"routine={rid} id={item['id']} withholding Gmail actions "
                "until source expansion succeeds"
            )

    _keep_replay(record, source, candidate)

    # Two-phase. The note on disk is the expensive, irreversible half, so it is
    # ledgered immediately — with the whole action list marked pending, so that
    # dying here leaves the triage recoverable rather than lost. Recording only
    # after triage would instead risk a duplicate note on the next run.
    actions_to_apply = [] if (memory_failed or item.get("expand_fallback")) else action_list
    if actions_to_apply:
        record["actions_pending"] = list(actions_to_apply)
    if transcript_module is not None and base_dir is not None:
        receipt_status = (
            "failed" if record.get("memory_error") or record.get("memory_held")
            or record.get("memory") == MEMORY_PARKED
            else "processed"
        )
        details = {
            "calendar_match": calendar_match,
            "memory": record.get("memory"),
            "memory_entry_id": record.get("memory_entry_id"),
        }
        if record.get("memory_error"):
            details.update({
                "failure_kind": "memory-error",
                "error": record["memory_error"],
            })
        elif record.get("memory") == MEMORY_PARKED:
            details.update({
                "failure_kind": "memory-parked",
                "error": record.get("memory_parked_error"),
            })
        transcript_module.write_receipt(base_dir, receipt_status, item, details)
        processed.record_resolving(
            item["id"], record, item["source_id"]
        )
        confirm = getattr(transcript_module, "confirm", None)
        if confirm is not None:
            confirm(item, record)
    elif (
        not record.get("memory_error") and not record.get("memory_held")
        and not record.get("expand_fallback")
    ):
        processed.record_resolving(
            item["id"], record,
            record.get("memory_thread_source_id")
            or record.get("memory_source_id") or item.get("source_id"),
        )
    else:
        processed.record(item["id"], record)

    if actions_to_apply:
        applied, pending = actions.apply(item["id"], actions_to_apply, label)
        processed.record(item["id"], _with_action_outcome(record, applied, pending))
        if pending:
            totals["pending_actions"] += 1
    return record


MEMORY_PARKED = "memory_error_parked"
# A model call the CLI stopped on its budget or its turn limit stops the same
# way on the same input, at the full price of the call each time: the
# candidate is parked at this many stops (one retry, in case the first call
# paid for a cache the second one reads).
LIMIT_STOP_ATTEMPTS = 2
# `memory_parked_stage` of a row parked before any memory add was tried.
PARKED_AT_ANALYZE = "analyze"


# Stopped analyze calls of this run: one dict per stop, so
# _settle_analyze_stops can tell one oversized candidate from a setting that
# stops every call. _RUN_ANALYZE_OK holds the (routine id, analyze settings)
# pairs that had at least one analyze call succeed in this run (a handler
# may set its own budget or model, see _analyze_profile). Both are reset by
# run().
_RUN_ANALYZE_STOPS = []
_RUN_ANALYZE_OK = set()
# The source kinds `retry-parked` can bring back (retry_parked._SOURCE_CHECKS
# must list the same ones): every other source moves a cursor past the item.
# The REPLAY_SOURCES do too, and are offered from the ledger instead.
RETRYABLE_PARKED_KINDS = (
    "gmail", "mila", "whatsapp", "mi", "slack_mcp", "gmail_mcp")
# What the uncounted stops of one candidate may cost before it parks anyway
# (see _settle_analyze_stops): each stopped call costs about its budget.
ANALYZE_EXEMPT_SPEND_USD = 1.0
_ANALYZE_STOP_FIELDS = (
    "analyze_error", "analyze_attempts", "analyze_first_attempt_at",
    "analyze_exempt_runs", "analyze_exempt_first_at",
    "analyze_exempt_spend_usd", "analyze_unsettled",
)


def _prior_analyze_stops(previous):
    """The stops already recorded on a candidate's ledger row, in the shape
    _exempt_run takes: `count` and `first` (counted stops), `outage` and
    `outage_first` (runs in which every call stopped, which do not count),
    plus `spend`, what those uncounted stops have cost."""
    previous = previous if isinstance(previous, dict) else {}

    def number(key):
        value = previous.get(key)
        return value if type(value) is int and value > 0 else 0

    def stamp(key, count):
        value = previous.get(key)
        return value if count and isinstance(value, str) and value else None

    count, exempt = number("analyze_attempts"), number("analyze_exempt_runs")
    spend = previous.get("analyze_exempt_spend_usd")
    return {
        "count": count, "first": stamp("analyze_first_attempt_at", count),
        "outage": exempt,
        "outage_first": stamp("analyze_exempt_first_at", exempt),
        "spend": float(spend) if exempt and type(spend) in (int, float)
        and spend > 0 else 0.0,
    }


def _keep_analyze_stops(record, error, prior):
    """Write an `analyze_error` row's counters (see _prior_analyze_stops)."""
    for key in _ANALYZE_STOP_FIELDS:
        record.pop(key, None)
    record["analyze_error"] = str(error)[:300]
    if prior["count"]:
        record["analyze_attempts"] = prior["count"]
        record["analyze_first_attempt_at"] = prior["first"]
    if prior["outage"]:
        record["analyze_exempt_runs"] = prior["outage"]
        record["analyze_exempt_first_at"] = prior["outage_first"]
        record["analyze_exempt_spend_usd"] = round(prior["spend"], 4)
    return record


def _park_analyze_stop(processed, item_id, record, reason, stops, first):
    """Settle an `analyze_error` row as parked at the analyze step. `stops`
    is every stop the candidate had, counted or not."""
    error = record.get("analyze_error")
    for key in _ANALYZE_STOP_FIELDS:
        record.pop(key, None)
    _park_record(record, reason, stops, first, error)
    record["memory_parked_stage"] = PARKED_AT_ANALYZE
    processed.record_resolving(
        item_id, record,
        record.get("memory_source_id") or record.get("source_id"))
    kind = record.get("source_kind")
    # A turn-limit stop of a one-turn call means the model tried to use a
    # tool: a larger budget does not change that.
    setting = ("Raise analyze.max_budget_usd or exclude the item"
               if "budget" in reason else
               "Exclude the item or change the routine's instruction")
    remedy = (
        f"{setting}, then run `daemon.py retry-parked`"
        if kind in RETRYABLE_PARKED_KINDS else
        f"`retry-parked` cannot bring a {kind or 'cursor'} item back (its "
        f"source has moved past it). {setting} so the next ones pass; "
        "this one is captured again only when its source lists new activity "
        "for it"
    )
    log(f"routine={record.get('rule_id')} PARKED id={item_id} ({reason}, "
        f"{stops} stop(s)); not retried. {remedy}")


def _analyze_stop(routine, source, item, processed, exc, totals, handler_id,
                  candidate=None):
    """The ledger record of a candidate whose analyze call the CLI stopped on
    its own limit (claude_bridge.BridgeLimitStop), written to the ledger.

    Without a record the candidate would be matched as new on every tick and
    cost its full budget each time, for as long as it matches, holding its
    source's cursor. So the stop leaves an `analyze_error` row, which every
    source lists again and the next run retries. The row keeps the counters
    it had: this stop is counted at the end of the run
    (_settle_analyze_stops), when it is known whether it was one oversized
    candidate or a setting that stopped every call. Until then the row is
    marked `analyze_unsettled`. A run that ends before that step (killed, or
    the settle failed) leaves the mark, and the candidate's next stop keeps
    the unsettled one as an uncounted stop with its cost: that never parks a
    candidate early, and it is bounded by the same money bound, applied here,
    so a daemon whose runs never reach their end cannot retry for ever. A
    parked row (MEMORY_PARKED, with
    `memory_parked_stage: analyze`) is settled: the next run skips it and its
    source's cursor moves on. `status` counts it as `N memory parked`;
    `retry-parked` lists it, and retries it for the sources it can re-drive
    (RETRYABLE_PARKED_KINDS).
    Any other failure of the call is still raised, and retried as before.
    """
    rid = routine["id"]
    previous = processed.get(item["id"])
    prior = _prior_analyze_stops(previous)
    subtype = exc.subtype if isinstance(exc.subtype, str) else "unknown"
    spent_out = False
    earlier = next((stop for stop in _RUN_ANALYZE_STOPS
                    if stop["id"] == item["id"]), None)
    if earlier is not None:
        prior = earlier["prior"]  # twice in this run: one stop, not two
    elif isinstance(previous, dict) and previous.get("analyze_unsettled"):
        prior, spent_out = _exempt_run(
            prior, previous.get("processed_at") or utc_now_iso(), routine)
        prior["spend"] += _analyze_budget(routine)
        spent_out = spent_out or (
            prior["spend"] >= ANALYZE_EXEMPT_SPEND_USD
            and prior["outage"] >= LIMIT_STOP_ATTEMPTS)
    record = {
        "rule_id": rid,
        "source_kind": source["kind"],
        "source_id": item.get("source_id"),
        "processed_at": utc_now_iso(),
    }
    # The source's stable id (a Gmail item has it in its frontmatter only):
    # the Gmail replay and `retry-parked` find the thread by it.
    memory_source_id = memory_sink.source_id_for(item)
    if memory_source_id:
        record["memory_source_id"] = memory_source_id
    if handler_id:
        record["handler_id"] = handler_id
    _keep_analyze_stops(record, exc, prior)
    _keep_replay(record, source, candidate)
    totals["errors"] += 1
    log(f"routine={rid} ERROR id={item['id']}: {exc}")
    if spent_out:  # only ever after runs that did not reach their settle
        _park_analyze_stop(
            processed, item["id"], record, f"repeated stop ({subtype})",
            prior["outage"] + 1, prior["outage_first"])
        return record
    record["analyze_unsettled"] = True
    processed.record(item["id"], record)
    _RUN_ANALYZE_STOPS.append({
        "id": item["id"], "key": (rid, _analyze_profile(routine)),
        "routine": routine,
        "prior": prior, "subtype": subtype,
    })
    return record


def _analyze_profile(routine):
    """What decides whether a call of this (effective) routine hits its
    limit, as a key: the provider, the model and the budget. A handler
    usually overrides the instruction only and so shares its routine's key (a
    routine-wide bad budget is seen across handlers); one with its own budget
    or model is judged by its own calls."""
    analyze = routine.get("analyze")
    analyze = analyze if isinstance(analyze, dict) else {}
    return (str(analyze.get("provider")), str(analyze.get("model")),
            _analyze_budget(routine))


def _analyze_budget(routine):
    """What one analyze call of this routine may cost (llm.analyze)."""
    value = (routine.get("analyze") or {}).get("max_budget_usd")
    if type(value) in (int, float) and value > 0:
        return float(value)
    return claude_bridge.DEFAULT_COMPLETE_BUDGET_USD


def _settle_analyze_stops(processed, dry_run):
    """End of run: count this run's stopped calls, and park the candidates
    that earned it, unless the run shows the cause is the setting.

    When two or more candidates of a routine (with the same analyze settings:
    a handler may have its own budget) stopped and not one analyze call of it
    succeeded in this run, the limit itself is the likely cause (a budget
    set too low stops every call). The stop of a candidate that has no
    counted stop yet is then not counted and does not park: the row stays
    `analyze_error`, the run reports the error, and the candidate is tried
    again, so a backlog survives until the setting is fixed. That is bounded
    twice, and the candidate parks as a repeated stop at the first bound it
    reaches:
    - by money: its uncounted stops have cost about ANALYZE_EXEMPT_SPEND_USD.
      Each run adds the budget then in force (analyze.max_budget_usd), so 4
      runs at the default 0.25 and 100 at 0.01; never before
      LIMIT_STOP_ATTEMPTS runs, whatever the budget;
    - by time, like a memory outage (_exempt_run): memory.max_error_attempts
      such runs over at least 24 hours.

    Any other stop counts: one candidate stopping alone, a stop beside a
    call that worked, or a candidate that already has a counted stop (it
    stopped while the setting was shown to work). At LIMIT_STOP_ATTEMPTS
    counted stops the candidate parks.
    """
    stops = {}
    for stop in _RUN_ANALYZE_STOPS:
        stops[stop["id"]] = stop  # the same candidate twice is one stop
    _RUN_ANALYZE_STOPS.clear()
    if dry_run or not stops:
        return
    by_profile = {}
    for stop in stops.values():
        by_profile.setdefault(stop["key"], []).append(stop)
    for key, group in by_profile.items():
        rid = key[0]
        setting_wide = len(group) >= 2 and key not in _RUN_ANALYZE_OK
        for stop in group:
            record = processed.get(stop["id"])
            if not isinstance(record, dict) or "analyze_error" not in record:
                continue
            record = dict(record)
            error, prior = record["analyze_error"], stop["prior"]
            subtype, now = stop["subtype"], utc_now_iso()
            if setting_wide and not prior["count"]:
                prior, exhausted = _exempt_run(prior, now, stop["routine"])
                prior["spend"] += _analyze_budget(stop["routine"])
                exhausted = exhausted or (
                    prior["spend"] >= ANALYZE_EXEMPT_SPEND_USD
                    and prior["outage"] >= LIMIT_STOP_ATTEMPTS)
                _keep_analyze_stops(record, error, prior)
                hint = ("analyze.max_budget_usd" if "budget" in subtype
                        else "the routine's instruction")
                log(f"routine={rid} analyze: the model call stopped on "
                    f"{subtype} for all {len(group)} candidates of this run "
                    "and none succeeded; treated as a setting problem "
                    f"(check {hint}), not counted id={stop['id']}")
                if exhausted:
                    _park_analyze_stop(
                        processed, stop["id"], record,
                        f"repeated stop ({subtype})", prior["outage"],
                        prior["outage_first"])
                else:
                    processed.record(stop["id"], record)
                continue
            counted = dict(prior, count=prior["count"] + 1,
                           first=prior["first"] or now)
            _keep_analyze_stops(record, error, counted)
            if counted["count"] >= LIMIT_STOP_ATTEMPTS:
                _park_analyze_stop(
                    processed, stop["id"], record,
                    f"analyze stopped ({subtype})",
                    counted["count"] + counted["outage"], counted["first"])
            else:
                processed.record(stop["id"], record)
                log(f"routine={rid} id={stop['id']}: the model call stopped "
                    f"on {subtype} (attempt {counted['count']} of "
                    f"{LIMIT_STOP_ATTEMPTS}); one more try on the next run, "
                    "then it is parked")


# A parked capture needs this many seconds between its first and its last
# counted attempt: a few quick failures in a row are an outage, not a verdict.
PARK_MIN_SPAN_SECONDS = 30 * 60
# An outage-exempt candidate parks (as "repeated outage") only once its first
# exempt run is this old, and it has had memory.max_error_attempts of them.
OUTAGE_PARK_AFTER_SECONDS = 24 * 3600
# Store trouble that says nothing about the candidate (the CLI cannot run, or
# produced nothing, or the disk is full): it neither counts nor parks.
_STORE_OUTAGE_MARKERS = (
    "no output besides embedder warnings", "no space left", "enospc",
    "disk full",
)
# Generic memory failures of this run: one dict per failed candidate, so
# _settle_memory_failures can tell one bad candidate from a store-wide
# outage (the same error on two or more candidates). Reset by run().
_RUN_MEMORY_FAILURES = []
# The memory step's own model calls that the CLI stopped on its limit in this
# run, and the (routine id, settings) pairs that had a capture go through:
# what _settle_sink_stops needs to tell one oversized candidate from a limit
# that stops every call (the same rule as _settle_analyze_stops).
_RUN_SINK_STOPS = []
_RUN_SINK_OK = set()


# What a FileNotFoundError names when it is the store CLI that cannot run.
_STORE_TOOLS = ("npx", "tsx", "node", "cli.ts")


def _is_store_outage(exc, routine=None):
    """A memory failure caused by the store's host, not by the candidate.

    A FileNotFoundError counts only when it names the program that runs the
    store (npx, tsx, node, the store CLI) or the store folder itself; one
    that names any other file (a candidate's attachment, say) is the
    candidate's own error.
    """
    if isinstance(exc, MissingBinary) or getattr(
            exc, "errno", None) == errno.ENOSPC:
        return True  # npx not installed, disk full
    if isinstance(exc, FileNotFoundError):
        missing = str(exc.filename or "")
        store = str(memory_sink.memory_cfg(routine or {}).get("store") or "")
        return (
            os.path.basename(missing) in _STORE_TOOLS
            or missing.endswith("src/cli.ts")
            or bool(store and missing == store)
        )
    text = str(exc).casefold()
    return any(marker in text for marker in _STORE_OUTAGE_MARKERS)


def _normalise_memory_error(exc):
    """The error text with ids, dates and numbers stripped, to compare errors
    of different candidates."""
    text = str(exc).casefold()
    text = re.sub(r"'[^']*'|\"[^\"]*\"", "'x'", text)
    text = re.sub(r"(?:[\w.~-]*/)+[\w.-]*", "path", text)
    text = re.sub(r"\b\d{4}-\d{2}-\d{2}-[\w-]+", "entry", text)
    text = re.sub(r"\b[a-z][a-z0-9_-]*:[^\s,;)\]]+", "id", text)
    text = re.sub(r"\b[0-9a-f]{8,}\b", "id", text)
    text = re.sub(r"\d+", "#", text)
    return re.sub(r"\s+", " ", text).strip()[:200]


def _seconds_between(first, last):
    """Seconds from one utc_now_iso() stamp to another; None when unreadable."""
    try:
        stamps = [
            datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
            for value in (first, last)
        ]
    except (TypeError, ValueError):
        return None
    return (stamps[1] - stamps[0]).total_seconds()


def _prior_memory_attempts(processed, item_id):
    """The failures already recorded for this candidate id, as a dict:
    `count` and `first` (counted attempts and the first one's stamp), and
    `outage` and `outage_first` (outage-exempt runs and the first one's
    stamp).

    From the ledger record of the same candidate id. A parked record starts
    again (an operator re-drive is a fresh start), as does a record that
    never failed.
    """
    fresh = {"count": 0, "first": None, "outage": 0, "outage_first": None}
    previous = processed.get(item_id) if processed is not None else None
    if not isinstance(previous, dict) or previous.get("memory") == MEMORY_PARKED:
        return fresh

    def number(key):
        value = previous.get(key)
        return value if isinstance(value, int) and value > 0 else 0

    def stamp(key, count):
        value = previous.get(key)
        return value if count and isinstance(value, str) else None

    count, outage = number("memory_attempts"), number("memory_outage_runs")
    return {
        "count": count, "first": stamp("memory_first_attempt_at", count),
        "outage": outage,
        "outage_first": stamp("memory_outage_first_at", outage),
    }


# The stops of the sink's own model call that no run counted (every capture
# of the run stopped, see _settle_sink_stops): how many runs, since when, what
# they have cost, and the mark of a stop no end of run has judged yet. Its own
# counters, apart from the outage's (`memory_outage_runs`): runs of a real
# outage must not bring a stop closer to its bounds.
_SINK_STOP_FIELDS = ("memory_stop_runs", "memory_stop_first_at",
                     "memory_stop_spend_usd", "memory_stop_unsettled")


def _prior_sink_stops(processed, item_id):
    """The uncounted stops recorded on a candidate's row, in the shape
    _exempt_run takes (`outage`, `outage_first`), with `spend` and
    `unsettled`. A parked row starts again."""
    previous = processed.get(item_id) if processed is not None else None
    if not isinstance(previous, dict) or previous.get("memory") == MEMORY_PARKED:
        previous = {}
    runs = previous.get("memory_stop_runs")
    runs = runs if type(runs) is int and runs > 0 else 0
    first = previous.get("memory_stop_first_at")
    spend = previous.get("memory_stop_spend_usd")
    return {
        "outage": runs,
        "outage_first": first if runs and isinstance(first, str) and first
        else None,
        "spend": float(spend) if runs and type(spend) in (int, float)
        and spend > 0 else 0.0,
        "unsettled": previous.get("memory_stop_unsettled") is True,
        "at": previous.get("processed_at"),
    }


def _keep_sink_stops(record, stops):
    """Write a _prior_sink_stops dict onto `record`."""
    for key in _SINK_STOP_FIELDS:
        record.pop(key, None)
    if stops["outage"]:
        record["memory_stop_runs"] = stops["outage"]
        record["memory_stop_first_at"] = stops["outage_first"]
        record["memory_stop_spend_usd"] = round(stops["spend"], 4)
    if stops.get("unsettled"):
        record["memory_stop_unsettled"] = True
    return record


def _sink_profile(routine):
    """What decides whether the memory step's model call hits its limit, as
    a key (see _analyze_profile): it runs with the routine's analyze settings
    and, when set, memory.extract_model."""
    return _analyze_profile(routine) + (
        str(memory_sink.memory_cfg(routine).get("extract_model")),)


def _keep_attempts(record, prior):
    """Write a prior-attempts dict (see _prior_memory_attempts) onto `record`."""
    for key, count, first, first_key in (
            ("memory_attempts", prior["count"], prior["first"],
             "memory_first_attempt_at"),
            ("memory_outage_runs", prior["outage"], prior["outage_first"],
             "memory_outage_first_at")):
        record.pop(key, None)
        record.pop(first_key, None)
        if count:
            record[key] = count
            record[first_key] = first
    return record


def _exempt_run(prior, now, routine):
    """The prior dict after one more outage-exempt run, and whether the
    candidate has now had too many.

    An outage neither counts toward the cap nor parks, but it is bounded: a
    candidate with at least memory.max_error_attempts exempt runs whose FIRST
    exempt run is 24 hours or more old is parked with the reason "repeated
    outage". So an afternoon off the network parks nothing (many runs, but
    not a day), while an error that merely looks like an outage cannot burn
    model calls forever. The count lives until a success or a new version.
    """
    prior = dict(prior)
    if prior["outage_first"] is None:
        prior["outage"], prior["outage_first"] = 0, now
    prior["outage"] += 1
    age = _seconds_between(prior["outage_first"], now)
    exhausted = (
        prior["outage"] >= memory_sink.max_error_attempts(routine)
        and age is not None and age >= OUTAGE_PARK_AFTER_SECONDS
    )
    return prior, exhausted


def _memory_failure(routine, processed, item_id, exc):
    """(attempts record, park reason or None) for a failed memory capture.

    The first item is the prior-attempts dict (see _prior_memory_attempts)
    updated for this failure. Attempts count per candidate id, which carries
    the version of sources that version their candidates (a new version
    starts at 0) and resets on success, because a success writes a fresh
    ledger record.
    - A refusal the store will repeat (memory_sink.MemoryRefused, a NAMED
      refusal) parks at once.
    - A model call the CLI stopped on its own limit
      (claude_bridge.BridgeLimitStop) is judged at the end of the run
      (_settle_sink_stops): it counts, and parks at LIMIT_STOP_ATTEMPTS
      whatever the cap and the span, unless the run shows the limit itself
      is the cause.
    - A shared dependency failure (network, rate limit, sign-in) or store
      trouble (_is_store_outage) is an outage: it neither counts nor parks,
      until it has had memory.max_error_attempts such runs over at least 24
      hours (_exempt_run).
    - Any other failure counts. At memory.max_error_attempts counted attempts,
      spread over at least PARK_MIN_SPAN_SECONDS, the candidate is eligible to
      park; run() decides that at its end (_settle_memory_failures), when it
      knows whether the same error hit other candidates too (a store-wide
      outage, which is exempt as well).
    """
    prior = _prior_memory_attempts(processed, item_id)
    now = utc_now_iso()
    if isinstance(exc, memory_sink.MemoryRefused):
        return dict(prior, count=prior["count"] + 1,
                    first=prior["first"] or now), exc.kind
    if isinstance(exc, claude_bridge.BridgeLimitStop):
        # The sink's own model call, stopped on its budget or turn limit:
        # as deterministic as in the analyze step, and judged like it at the
        # end of the run (_settle_sink_stops). Until then the row keeps the
        # counters it had plus `memory_stop_unsettled`; a stop whose run
        # never reached that step is later kept as an uncounted one with its
        # cost, bounded here by the same money bound (see _analyze_stop).
        subtype = exc.subtype if isinstance(exc.subtype, str) else "unknown"
        stops = _prior_sink_stops(processed, item_id)
        earlier = next((stop for stop in _RUN_SINK_STOPS
                        if stop["id"] == item_id), None)
        if earlier is not None:
            stops = earlier["stops"]  # twice in this run: one stop
        elif stops["unsettled"]:
            stops, spent_out = _exempt_run(stops, stops["at"] or now, routine)
            stops["spend"] += _analyze_budget(routine)
            if spent_out or (stops["spend"] >= ANALYZE_EXEMPT_SPEND_USD
                             and stops["outage"] >= LIMIT_STOP_ATTEMPTS):
                return dict(prior, first=stops["outage_first"],
                            stops=prior["count"] + stops["outage"] + 1), (
                    f"repeated stop ({subtype})")
        stops = dict(stops, unsettled=False)
        _RUN_SINK_STOPS.append({
            "id": item_id, "key": (routine["id"], _sink_profile(routine)),
            "routine": routine, "prior": prior, "stops": stops,
            "subtype": subtype,
        })
        return dict(prior, sink_stops=dict(stops, unsettled=True)), None
    if _is_shared_dependency_failure(exc) or _is_store_outage(exc, routine):
        updated, exhausted = _exempt_run(prior, now, routine)
        return updated, ("repeated outage" if exhausted else None)
    count = prior["count"] + 1
    first = prior["first"] or now
    span = _seconds_between(first, now)
    eligible = (
        count >= memory_sink.max_error_attempts(routine)
        and span is not None and span >= PARK_MIN_SPAN_SECONDS
    )
    _RUN_MEMORY_FAILURES.append({
        "id": item_id, "text": _normalise_memory_error(exc),
        "prior": prior, "eligible": eligible, "routine": routine,
    })
    return dict(prior, count=count, first=first), None


def _park_record(record, reason, attempts, first, error):
    """`record` settled as parked (the retry paths see no memory_error).

    Whatever parks it, the stops no run counted go with it: a parked row
    that retry-parked brings back starts again.
    """
    record.pop("memory_error", None)
    for field in _SINK_STOP_FIELDS:
        record.pop(field, None)
    record.pop(replay.MARK, None)  # a retry asked for (replay.py) ends here
    record.update({
        "memory": MEMORY_PARKED,
        "memory_attempts": attempts,
        "memory_first_attempt_at": first,
        "memory_parked_reason": reason,
        "memory_parked_error": str(error)[:300],
    })
    return record


UNLISTED_REASON = "no source lists it any more"
EXCLUDED_REASON = "its conversation is excluded from capture"
ROUTINE_GONE_REASON = "its routine no longer exists"


def _discovery_complete(base_dir, routines):
    """Whether every routines/*.yaml file is among `routines`. `discover`
    skips an empty file without a word, and a routine it skipped is not a
    deleted one: its rows must not be parked as if it were."""
    try:
        paths = [path for path in config.routines_dir(base_dir).glob("*.yaml")
                 if not path.name.startswith("_")]
    except OSError:
        return False
    listed = {str(r.get("_source_file")) for r in routines}
    return all(str(path) in listed for path in paths)


def _park_unlisted(processed, rid, item_id, entry, reason, why):
    """Park the marked row `entry` that nothing offers again (see
    `_settle_unlisted_retries`)."""
    record = dict(entry)
    stopped = record.get("analyze_error")
    error = (record.get("memory_error") or stopped
             or "the capture was held")
    for key in (*_ANALYZE_STOP_FIELDS, "analyze_error",
                "memory_held", "memory_retry_requested_at"):
        record.pop(key, None)
    made = record.get("memory_attempts") or 0
    _park_record(record, reason, made,
                 record.get("memory_first_attempt_at"), error)
    if stopped:
        record["memory_parked_stage"] = PARKED_AT_ANALYZE
    record["processed_at"] = utc_now_iso()
    processed.record_resolving(
        item_id, record,
        record.get("memory_thread_source_id")
        or record.get("memory_source_id") or record.get("source_id"))
    log(f"routine={rid} memory PARKED id={item_id} "
        f"({reason}: {why}); not retried")


def _settle_unlisted_retries(routines, processed, dry_run, known_ids=None):
    """End of run: park a row `retry-parked` marked (replay.MARK) that no
    source of its routine offers any more, because its query or channel was
    removed since, or its routine was (`known_ids`: every routine id there
    is). Nothing else would ever try the row again or park it."""
    if dry_run:
        return
    for routine in routines:
        for kind, module in REPLAY_SOURCES.items():
            sources = [source for source in config.sources(routine)
                       if source.get("kind") == kind]
            for item_id, entry in replay.marked(
                    processed, routine["id"], kind):
                reasons = [module.replay_refusal(source, item_id, entry)
                           for source in sources]
                if None in reasons:
                    continue
                why = next((r for r in reasons
                            if r != replay.NOT_LISTED_HERE),
                           replay.NOT_LISTED_HERE)
                _park_unlisted(
                    processed, routine["id"], item_id, entry,
                    EXCLUDED_REASON if why == slack_mcp.EXCLUDED_REFUSAL
                    else UNLISTED_REASON, why)
    if known_ids is None:
        return
    gone = {
        entry.get("rule_id") for _item_id, entry in list(processed.items())
        if isinstance(entry, dict) and entry.get(replay.MARK)
        and isinstance(entry.get("rule_id"), str)
        and entry["rule_id"] not in known_ids
    }
    for rid in sorted(gone):
        for kind in REPLAY_SOURCES:
            for item_id, entry in replay.marked(processed, rid, kind):
                _park_unlisted(processed, rid, item_id, entry,
                               ROUTINE_GONE_REASON,
                               "no routine of that id is configured")


def _settle_memory_failures(processed, dry_run):
    """End of run: park the candidates that earned it, spare an outage's.

    The same normalised error on two or more candidates of this run is a
    store-wide outage: none of those failures counts toward the cap, and none
    parks. A failure that stands alone and reached the cap (and the minimum
    span) parks now.
    """
    failures = list(_RUN_MEMORY_FAILURES)
    _RUN_MEMORY_FAILURES.clear()
    if dry_run or not failures:
        return
    by_text = {}
    for failure in failures:
        by_text.setdefault(failure["text"], []).append(failure)
    for text, group in by_text.items():
        outage = len({f["id"] for f in group}) >= 2
        for failure in group:
            record = processed.get(failure["id"])
            if not isinstance(record, dict) or "memory_error" not in record:
                continue
            record = dict(record)
            rid = record.get("rule_id")
            if outage:
                # Not counted: back to the prior attempts, plus one exempt
                # run (bounded, see _exempt_run).
                prior, exhausted = _exempt_run(
                    failure["prior"], utc_now_iso(), failure["routine"])
                _keep_attempts(record, prior)
                log(f"routine={rid} memory: the same error hit "
                    f"{len({f['id'] for f in group})} candidates in this run; "
                    f"treated as a store outage, not counted "
                    f"id={failure['id']}")
                if exhausted:
                    _park_record(record, "repeated outage", prior["count"],
                                 prior["first"], record["memory_error"])
                    processed.record_resolving(
                        failure["id"], record,
                        record.get("memory_thread_source_id")
                        or record.get("memory_source_id")
                        or record.get("source_id"))
                    log(f"routine={rid} memory PARKED id={failure['id']} "
                        f"(repeated outage, {prior['outage']} exempt runs); "
                        "not retried")
                else:
                    processed.record(failure["id"], record)
            elif failure["eligible"]:
                attempts = record.get("memory_attempts")
                _park_record(record, "attempts", attempts,
                             record.get("memory_first_attempt_at"),
                             record["memory_error"])
                processed.record_resolving(
                    failure["id"], record,
                    record.get("memory_thread_source_id")
                    or record.get("memory_source_id")
                    or record.get("source_id"))
                log(f"routine={rid} memory PARKED id={failure['id']} "
                    f"(attempts, {attempts} attempts); not retried")


def _settle_sink_stops(processed, dry_run):
    """End of run: count the stops of the memory step's own model call, and
    park the candidates that earned it, unless the run shows the cause is the
    setting. The rule of _settle_analyze_stops: two or more candidates of a
    routine (with the same settings) stopped and not one such call of it came
    back in this run (_RUN_SINK_OK), so the stop of a candidate with no
    counted failure is not counted. It is an uncounted run with counters of
    its own (`memory_stop_runs`, ...), bounded by what such stops have cost
    (ANALYZE_EXEMPT_SPEND_USD, never before LIMIT_STOP_ATTEMPTS runs) and by
    time (_exempt_run), and then parks as a repeated stop. Any other stop
    counts as a memory failure (`memory_attempts`), and parks at
    LIMIT_STOP_ATTEMPTS counted failures.
    """
    stops = {}
    for stop in _RUN_SINK_STOPS:
        stops[stop["id"]] = stop  # the same candidate twice is one stop
    _RUN_SINK_STOPS.clear()
    if dry_run or not stops:
        return
    by_profile = {}
    for stop in stops.values():
        by_profile.setdefault(stop["key"], []).append(stop)
    for key, group in by_profile.items():
        rid = key[0]
        setting_wide = len(group) >= 2 and key not in _RUN_SINK_OK
        for stop in group:
            record = processed.get(stop["id"])
            if (not isinstance(record, dict) or "memory_error" not in record
                    or record.get("memory_stop_unsettled") is not True):
                continue
            record = dict(record)
            prior, uncounted = stop["prior"], stop["stops"]
            subtype, now = stop["subtype"], utc_now_iso()
            reason = None
            if setting_wide and not prior["count"]:
                uncounted, exhausted = _exempt_run(
                    uncounted, now, stop["routine"])
                uncounted["spend"] += _analyze_budget(stop["routine"])
                exhausted = exhausted or (
                    uncounted["spend"] >= ANALYZE_EXEMPT_SPEND_USD
                    and uncounted["outage"] >= LIMIT_STOP_ATTEMPTS)
                hint = ("analyze.max_budget_usd" if "budget" in subtype
                        else "the routine's memory settings")
                log(f"routine={rid} memory: the model call stopped on "
                    f"{subtype} for all {len(group)} candidates of this run "
                    "and none came back; treated as a setting problem "
                    f"(check {hint}), not counted id={stop['id']}")
                if exhausted:
                    reason = f"repeated stop ({subtype})"
                    made, first = (uncounted["outage"],
                                   uncounted["outage_first"])
            else:
                prior = dict(prior, count=prior["count"] + 1,
                             first=prior["first"] or now)
                _keep_attempts(record, prior)
                if prior["count"] >= LIMIT_STOP_ATTEMPTS:
                    reason = f"model call stopped ({subtype})"
                    made, first = (prior["count"] + uncounted["outage"],
                                   prior["first"])
            _keep_sink_stops(record, dict(uncounted, unsettled=False))
            if reason is None:
                processed.record(stop["id"], record)
                continue
            _park_record(record, reason, made, first, record["memory_error"])
            processed.record_resolving(
                stop["id"], record,
                record.get("memory_thread_source_id")
                or record.get("memory_source_id")
                or record.get("source_id"))
            log(f"routine={rid} memory PARKED id={stop['id']} ({reason}, "
                f"{made} attempt{'' if made == 1 else 's'}); not retried")


def _stream_for(routine, item):
    """The `streams:` entry matching this item, or {}.

    One routine often covers several recurring report streams that differ only
    in what they should be called and which label they belong under. That is a
    pure lookup, so it is declared rather than left to the model to judge.

    Keys match against the subject by default, which is the stable identity of a
    recurring report — a colleague replying into the thread does not change it,
    where the sender would. `from:` prefixes a key to match the sender instead.
    """
    meta = item.get("frontmatter", {})
    subject = (meta.get("email_subject") or "").lower()
    sender = (meta.get("email_from") or "").lower()
    for needle, cfg in (routine.get("streams") or {}).items():
        key = needle.lower()
        haystack, key = (sender, key[5:].strip()) if key.startswith("from:") else (subject, key)
        if key in haystack:
            return cfg or {}
    return {}


_SUBJECT_REPORT_DATE = re.compile(
    r"(?<!\d)(?P<day>[0-3]?\d)[./-](?P<month>[01]?\d)[./-]"
    r"(?P<year>20\d{2}|\d{2})(?!\d)"
)
_SUBJECT_TEXT_REPORT_DATE = re.compile(
    r"(?<!\d)(?P<day>[0-3]?\d)(?:st|nd|rd|th)?\s+"
    r"(?P<month>january|february|march|april|may|june|july|august|"
    r"september|october|november|december)\s+"
    r"(?P<year>20\d{2}|\d{2})(?!\d)",
    re.IGNORECASE,
)
_MONTH_NUMBER = {
    name: number
    for number, name in enumerate(
        (
            "january", "february", "march", "april", "may", "june",
            "july", "august", "september", "october", "november",
            "december",
        ),
        start=1,
    )
}


def _strip_quoted_history(body):
    """Return only the newest plain-text reply and whether history was removed.

    Gmail's plain-text body includes the complete quoted conversation. That is
    useful for ordinary correspondence but wrong when each reply is itself a
    fresh recurring report: the model would merge several weeks. This helper is
    intentionally opt-in through ``streams.*.message_updates``.
    """
    lines = (body or "").splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        lower = stripped.casefold()
        if re.match(r"^-{2,}\s*original message\s*-{2,}$", stripped, re.I):
            return "\n".join(lines[:index]).strip(), True

        # Outlook-style quoted headers are strong evidence. A naked `From:`
        # line in a report is not enough: require the adjacent Sent/Subject
        # fields as corroboration.
        if lower.startswith("from:") and _looks_like_quoted_header(lines, index):
            return "\n".join(lines[:index]).strip(), True

        # Some clients place an underscore rule before the same header block.
        # The rule alone may be legitimate report formatting, so only remove it
        # when the following non-empty line begins a corroborated header.
        if re.match(r"^_{5,}$", stripped):
            header_index = _next_nonempty_line(lines, index + 1)
            if (
                header_index is not None
                and lines[header_index].strip().casefold().startswith("from:")
                and _looks_like_quoted_header(lines, header_index)
            ):
                return "\n".join(lines[:index]).strip(), True

        # Gmail's "On <date>, <person> wrote:" attribution may wrap across a
        # few lines. Require the attribution *and* a following quoted `>` line;
        # `>10% growth` in fresh report content must never be a cutoff by itself.
        if lower.startswith("on "):
            for end in range(index, min(len(lines), index + 6)):
                attribution = " ".join(
                    part.strip() for part in lines[index:end + 1]
                )
                quote_index = _next_nonempty_line(lines, end + 1)
                if (
                    re.match(r"^On .+\bwrote:\s*$", attribution, re.I)
                    and quote_index is not None
                    and lines[quote_index].lstrip().startswith(">")
                ):
                    return "\n".join(lines[:index]).strip(), True

    return (body or "").strip(), False


def _next_nonempty_line(lines, start):
    for index in range(start, len(lines)):
        if lines[index].strip():
            return index
    return None


def _looks_like_quoted_header(lines, start):
    header = " ".join(
        candidate.strip().casefold()
        for candidate in lines[start:start + 8]
    )
    return " sent:" in f" {header}" and " subject:" in f" {header}"


def _report_date_from_subject(subject):
    """Return a valid day-first report date embedded in a subject, if any.

    Supports numeric D/M/YYYY and textual forms such as ``1st July 2026``.
    Invalid or vague periods are deliberately ignored so the normalized Gmail
    date remains the safe fallback.
    """
    matches = [
        (match, int(match.group("month")))
        for match in _SUBJECT_REPORT_DATE.finditer(subject or "")
    ]
    matches.extend(
        (match, _MONTH_NUMBER[match.group("month").casefold()])
        for match in _SUBJECT_TEXT_REPORT_DATE.finditer(subject or "")
    )
    for match, month in sorted(matches, key=lambda value: value[0].start()):
        year = int(match.group("year"))
        if year < 100:
            year += 2000
        try:
            return datetime.date(
                year,
                month,
                int(match.group("day")),
            ).isoformat()
        except ValueError:
            continue
    return None


def _static_label(routine, item):
    """The configured label for this item: per-stream first, then routine-wide."""
    return _stream_for(routine, item).get("label") or routine.get("label")


def _validated_label(name, label_catalog, rid, catalog=None):
    """Resolve a configured label, case-insensitively.

    Goes through the Catalog when there is one so a miss refetches before being
    reported — a cached catalog must never turn a real label into a false error.
    """
    match = (catalog.resolve(name) if catalog
             else {n.lower(): n for n in label_catalog}.get(name.lower()))
    if not match:
        raise RuntimeError(
            f"routine={rid} label {name!r} does not exist in Gmail; "
            f"create it first or fix the routine"
        )
    return match


def _with_action_outcome(record, applied, pending):
    """Fold an action result into a ledger entry."""
    updated = dict(record)
    updated["actions_applied"] = sorted(set(record.get("actions_applied", [])) | set(applied))
    if pending:
        updated["actions_pending"] = pending
    else:
        updated.pop("actions_pending", None)
    return updated


def _retry_pending_actions(routine, processed, dry_run, totals):
    """Re-apply triage that failed on an earlier run.

    Retried by ledger id rather than by re-querying: once `archive` succeeds the
    item no longer matches an `in:inbox` query, so a query-driven retry could
    never reach the leftovers. Actions are idempotent, so replaying a partially
    applied sequence is safe.
    """
    rid = routine["id"]
    if not any(source.get("kind") == "gmail" for source in config.sources(routine)):
        return
    for item_id, entry in processed.items():
        if entry.get("rule_id") != rid:
            continue
        pending = entry.get("actions_pending")
        if not pending:
            continue
        if dry_run:
            log(f"routine={rid} [dry-run] would retry pending actions on {item_id}: "
                f"{', '.join(pending)}")
            continue
        log(f"routine={rid} retrying pending actions on {item_id}: {', '.join(pending)}")
        applied, still_pending = actions.apply(item_id, pending, entry.get("gmail_label_applied"))
        processed.record(item_id, _with_action_outcome(entry, applied, still_pending))
        if still_pending:
            totals["pending_actions"] += 1
        else:
            log(f"routine={rid} pending actions cleared for {item_id}")


def _reconcile_gmail_chat_followups(routine, processed, dry_run=False):
    """Resolve tracked Chat follow-ups once their Gmail queue item is archived."""
    rid = routine["id"]
    tracked = [
        (item_id, entry)
        for item_id, entry in processed.items()
        if (
            entry.get("rule_id") == rid
            and entry.get("gmail_followup_open") is True
        )
    ]
    if not tracked:
        return 0

    active_threads = {
        item.get("thread_id") or item.get("message_id")
        for item in gmail.search(GMAIL_CHAT_FOLLOWUP_QUERY, 0)
    }
    resolved = 0
    failures = []
    for item_id, entry in tracked:
        thread_id = entry.get("gmail_thread_id") or item_id
        if thread_id in active_threads:
            continue
        memory_entry_id = entry.get("memory_entry_id")
        if not memory_entry_id:
            failures.append(
                f"tracked follow-up {item_id} left Inbox before its memory "
                "todo was created"
            )
            continue
        if dry_run:
            log(
                f"routine={rid} [dry-run] would resolve archived Gmail "
                f"follow-up {item_id} (memory={memory_entry_id})"
            )
            resolved += 1
            continue

        try:
            outcome = memory_sink.resolve_followup(
                routine,
                memory_entry_id=memory_entry_id,
                thread_id=thread_id,
                title=entry.get("gmail_followup_title") or "Chat follow-up",
            )
        except Exception as exc:
            failures.append(f"{item_id}: {exc}")
            continue
        updated = dict(entry)
        updated.update({
            "gmail_followup_open": False,
            "gmail_followup_resolved_at": utc_now_iso(),
            "gmail_followup_resolution_entry_id": outcome.get(
                "memory_entry_id"
            ),
        })
        processed.record(item_id, updated)
        resolved += 1
        log(
            f"routine={rid} resolved archived Gmail follow-up {item_id} "
            f"via {outcome.get('memory_entry_id') or 'memory'}"
        )
    if failures:
        raise RuntimeError(
            f"{len(failures)} follow-up(s) remain unresolved: "
            + "; ".join(failures[:3])
        )
    return resolved
