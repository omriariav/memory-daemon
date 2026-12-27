# Unified inbox

`python daemon.py inbox` is a keyboard-first terminal inbox over several
sources. This page is the contract: the item format, the source-command
protocol, the built-in `events` source, local state and settings.

Version: see [docs/inbox-changelog.md](inbox-changelog.md); `python daemon.py
inbox --version` prints it.

The inbox reads and triages. Replies are not sent: `reply` and `nudge` are part
of the format but the UI refuses them until phase 2. Version 0.3.0 adds the
first two writes, both opt-in: [RSVP on pending
invites](#rsvp-on-pending-invites) and [save to memory](#save-to-memory).
Everything else is a local mark. Version 0.4.0 adds two read-only helpers:
the [Context pane](#context-pane-c) and an [AI summary](#ai-summary-i).

## Install and run

```sh
pip install 'textual>=8.2,<9' python-bidi   # python-bidi is only for Hebrew in visual order
python daemon.py inbox --demo [--empty]     # invented data; nothing is read or written
python daemon.py inbox [--base-dir DIR]     # DIR holds state/ and inbox.yaml (default: this checkout)
```

Without Textual the command prints the install hint and exits 2; the rest of
the daemon never imports it. Press `?` for keys, `ctrl+p` for the palette.

## Item format v1

One item is one JSON object:

```json
{"v": 1, "id": "events:3f9a1c0d2b7e4a58", "source": "calendar",
 "section": "fyi", "urgency": "digest",
 "sender": "Ann Example", "where": "calendar",
 "gist": "Updated: Weekly sync (2030-01-08T10:00:00+00:00)",
 "ts": 1893492000.0, "link": null,
 "thread": [{"who": "start", "ts": 1893492000.0, "text": "09:00 -> 10:00"}],
 "draft": null, "actions": ["ack", "open"], "meta": {}}
```

| Field | Type | Rule |
| --- | --- | --- |
| `v` | int | exactly `1` |
| `id` | string | 1 to 200 chars, no control characters. Stable across polls and scoped to its source, e.g. `events:<event id>`. Done, snooze and ack marks are keyed by it. |
| `source` | string | `slack`, `email`, `calendar`, `recording`, `alert`, `drive`, `sheet`, `other` (picks the glyph and the `f` filter) |
| `section` | string | `urgent`, `needs_reply`, `waiting`, `fyi` |
| `urgency` | string | `urgent` or `digest` |
| `sender`, `where` | string | one line, up to 200 chars |
| `gist` | string | one line, up to 120 chars |
| `ts` | number | epoch seconds (finite, not negative) |
| `link` | string or null | `http://` or `https://` URL with a host and no whitespace, control (C0/C1) characters or DEL, or null |
| `thread` | list | `{"who": str, "ts": number, "text": str}` objects, up to 100, oldest first. Slack items are rendered as Slack mrkdwn, every other source as plain text. |
| `draft` | string or null | suggested reply text, up to 8000 chars |
| `actions` | list | no duplicates, a subset of `reply`, `ack`, `done`, `snooze`, `nudge`, `open` |
| `meta` | object | opaque to the inbox apart from the keys below; handed back to the source by `act` (with `memory_id` and `thread_memory_id` possibly added by the inbox, see below). Five optional keys are read, and `meta.task`, `meta.todo` and `meta.ask` (strings: what the owner is to do, shown as `To do:` in an I OWE item's Thread pane, see [Thread pane of an I OWE item](#thread-pane-of-an-i-owe-item)) (plus `meta.channel_id`, `meta.thread_ts` and `meta.message_ts`, read only for the [memory match](#already-in-memory) when there is no valid `reply_to`, never for sending): `meta.thread_note`, a string shown as one dim line above the thread (cleaned to one line, cut at 200 chars; an item with an empty `thread` and a note shows only the note), `meta.reply_to`, the Slack destination of a send or a reaction (see [The `reply_to` contract](#the-reply_to-contract)), `meta.suggested_reaction`, an emoji name (`^[a-z0-9_+\-]{1,64}$`) that the react picker preselects (see [Slack reactions](#slack-reactions-e)), and `meta.memory_id`, the id of the memory entry the item is already saved as (`^[a-z0-9][a-z0-9-]{0,200}$`; a command source may set it; the inbox itself also **adds** it to the item of any source when the daemon's events say the item is in memory, see [Already in memory](#already-in-memory), and adds `meta.thread_memory_id` when only a Slack thread is, so both reach the save, context, precheck and custom-action commands in the item they receive), and `meta.thread_fixed`, `true` for a thread that is a fixed list of labelled entries (an alert's): it is not reversed by the thread order and gets no thread-start marker, and `meta.last_seen_ts`, a number (the time of the newest message the source knows of), which an `act` call sends back as `seen.last_seen_ts` for the source's compare-and-set (see [Acts](#acts)), and `meta.away_until` and `meta.away_note`, which mark the person an item waits on as away (a badge, and the nudge is held; see [Away items](#away-items-metaaway_until-metaaway_note)) |

All fields are required. Unknown extra keys are ignored and dropped.

How the UI uses `actions`: `ack` enables `a` (acknowledge), `reply` enables the
draft and `a`/`e`, `nudge` (in `waiting`) enables `n`, `open` enables `o` (hidden for an
item with a null `link`). `done` and `snooze` always work, because
they are local marks; listing them only tells phase 2 that the source wants an
`act` call as well.

### Untrusted text

Every string from a source is display text from somebody else. The inbox
strips ANSI escapes, control characters and bidi overrides/embeddings/isolates
(LRM, RLM and ALM are kept), flattens single-line fields, and cuts a `gist`
longer than 120 characters instead of rejecting it. Text is drawn as plain
text, never as markup, so a title such as `[b]x[/b]` stays literal. Sources
should still send clean data; `validate_item` in `workspace_daemon/inbox/items.py`
is the strict check and `parse_item` is sanitise-then-validate.

## Save protocol

`m` on any item saves it to memory by running the command configured as
`save:` in `inbox.yaml` (see [Save to memory](#save-to-memory)). There is no
default: the inbox never saves anything by itself. The command is any program,
run without a shell (`~` at the start of an argument is expanded). It is called
with **no extra arguments** and receives one JSON object on stdin:

```json
{"v": 1, "action": "save", "item": { ...the item v1 dict, as listed... }}
```

and prints one JSON object on stdout:

```json
{"ok": true, "message": "Saved to your memory", "memory_id": "m-123", "duplicate": false}
```

| Field | Type | Rule |
| --- | --- | --- |
| `ok` | bool | required; `false` is a failure and the inbox shows `message` |
| `message` | string | required; shown in the toast and the audit log (one line, cleaned) |
| `memory_id` | string or null | optional (null when left out), up to 200 chars |
| `duplicate` | bool | optional (false when left out). `ok: true` with `true`: already in memory, unchanged; this is a success (the toast says "Already in memory", the row gets the saved mark). `ok: false` with `true`: a likely duplicate, see below |
| `candidate` | object or null | optional, only read with `ok: false` and `duplicate: true`: `{"id": str, "title": str, "score": number}` (any part may be left out), the memory the item looks like |

**Likely duplicate.** A reply with `"ok": false, "duplicate": true` is not an
error. Its `memory_id` is null (nothing was saved); the existing memory's id is
`candidate.id`. The inbox shows `message` and the candidate in a "Possible
duplicate" modal (Cancel focused) offering "Save anyway". The modal does not
open by itself (it could land on top of another one and a stray key would
confirm it): a toast says "Possible duplicate, press m to review", and `m` on
that item opens it. Cancel saves nothing and adds no mark. Confirm waits out
the undo window again, then resends the same stdin with `"force": true` added.
If that forced call still answers `ok: false` it is shown as an error (the
inbox asks once). Any other `ok: false` is an error toast with `message`; a
failure is never shown as a save.

**Force.** After a duplicate answer and the user's "save anyway", the same
payload is sent again with `"force": true` added at the top level
(`{"v": 1, "action": "save", "item": {...}, "force": true}`); the command should
then save without its duplicate check. The key is absent on a first call.

The whole item travels on stdin only: the argv is exactly the configured list
and never contains item text. The same limits as command sources apply: the
configured `timeout_s` (default 30, 5 to 120), stdin written then closed, a
process group stopped whole on timeout, output stopped past 4 MB, and the last
64 KB of stderr kept (its tail is shown when the exit code is not 0). Unlike a
command source's `list`, a save that times out (or overflows) first gets
`SIGTERM` for the whole group and 5 seconds to clean up before the `SIGKILL`,
so a command's own child (a CLI it started) is not cut off mid-write. On
`SIGTERM` the command must stop and wait for any child processes it started
before it exits: the inbox sends `SIGKILL` to the whole group after the 5 s
grace, whatever is still running. A timeout is reported as "timed out after Ns;
the save may still complete": the command may have finished its work, so check
before saving again. A timeout, an oversized or non-JSON answer, a missing `ok`
or `message`, a wrong type, a non-zero exit or a program that will not start is
a failure: a toast with the reason, no mark. A save is never retried by the
inbox, so a command should treat a repeated item as `duplicate`. The `item` is
untrusted display text (see above); a command that writes it anywhere must
treat it as data.

## Context protocol

`c` opens the Context pane (see [Context pane](#context-pane-c)), which shows
what the command configured as `context:` in `inbox.yaml` returns for the
selected item. There is no default: without `context:` the inbox runs nothing
and `c` says "Context not configured". The command is any program, run without
a shell (`~` at the start of an argument is expanded). It is called with **no
extra arguments** and receives one JSON object on stdin:

```json
{"v": 1, "action": "context", "item": { ...the item v1 dict, as listed... }}
```

and prints one JSON object on one line on stdout:

```json
{"v": 1, "ok": true, "sections": [{"title": "Person", "lines": ["Role: Example engineer", "Team: Platform"]}], "message": null}
```

| Field | Type | Rule |
| --- | --- | --- |
| `v` | int | required, exactly `1` |
| `ok` | bool | required; `false` shows `message` in the pane instead of sections |
| `sections` | list | optional (empty when left out): `{"title": str, "lines": [str]}` objects; both keys required in each, every line a string |
| `message` | string or null | optional; shown for `ok: false` (cleaned to one line, cut at 300 characters). With `ok: true` it is ignored unless there are no sections |

**Caps.** Everything the command prints is untrusted display text (see
"Untrusted text"). Titles and lines are cleaned to one line with `clean_line`
(ANSI and OSC escapes, control characters and bidi overrides removed) and cut:
a title at 80 characters, a line at 300; only the first 6 sections and the first
40 lines of each are kept, and the whole answer stops at 20000 characters of
title and line text (what comes after is dropped). The raw output is limited to
256 KB: the command's process group is stopped past that and the pane shows
"response is too large". A wrong type, a missing `v`, `ok`, `title` or `lines`,
or output that is not JSON shows "bad response: ..." instead of partial text.

**The command must be read-only.** The inbox runs it on its own, every time
you select an item while the pane is open, and may run it again after a refresh
or a cache expiry; it can run for items you never act on. Do not let it send,
post, write or change anything. It also must exit within `timeout_s` (default
20, 2 to 60) or, on `SIGTERM`, stop and wait for any child processes it
started before it exits. A timeout sends `SIGTERM` to the whole process group
and `SIGKILL` 5 s later, whatever is still running (the same handling as the
save command); the pane says "timed out after Ns". A non-zero exit shows
`exit N` and the tail of stderr. Item text reaches the command only as JSON on
stdin, never in argv, and is untrusted: a command that writes or queries with
it must treat it as data. A command is never retried by the inbox; a failure
is cached for 30 s so the pane does not rerun a broken command on every key.

## Pane protocol

`V` peeks at the screen of an agent's pane and `J` jumps to it (see [Peek and
jump](#peek-and-jump-v-j)). Both run the command configured as `pane:` in
`inbox.yaml`. There is no default: without `pane:` the inbox runs nothing and
the keys say "Pane not configured". The command is any program, run without a
shell (`~` at the start of an argument is expanded). It is called with **no
extra arguments**, receives one JSON object on stdin and prints one JSON
object on one line on stdout. One program serves both calls; `action` says
which:

```json
{"v": 1, "action": "peek", "item": { ...the item v1 dict, as listed... }}
{"v": 1, "action": "jump", "item": { ...the item v1 dict, as listed... }}
```

The `item` is the agent row (`meta.kind: agent` with `meta.pane: true`). The
inbox never learns the id of the pane: the command finds the pane again from
the row, and answers `ok: false` when it cannot. The command must use the
row's `id` to find the pane and treat every other field as untrusted data.
When the selected row is a task row, the item is the agent row folded into it
(the staged layout) or started from it (`t`), when that agent row has a pane.
A Slack, mail or other row that is not a task has no pane, even when a task was
started from it.

`peek` answers:

```json
{"v": 1, "ok": true, "title": "build-bot · working", "lines": ["reading page 4 of 9", "..."], "message": null}
```

`jump` answers:

```json
{"v": 1, "ok": true, "message": "focused"}
```

| Field | Type | Rule |
| --- | --- | --- |
| `v` | int | required, exactly `1` |
| `ok` | bool | required; `false` shows `message` instead of the lines (peek) or in a toast (jump) |
| `lines` | list | `peek` only, optional (empty when left out): strings, the pane's text, top to bottom |
| `title` | string or null | `peek` only, optional; shown above the lines (cleaned to one line, cut at 80 characters) |
| `message` | string or null | optional; cleaned to one line and cut at 300 characters. For `jump`, the toast on success; for `peek` with `ok: false`, the reason |

**Caps.** Everything the command prints is untrusted display text (see
"Untrusted text"). Every line is cleaned to one line (ANSI and OSC escapes,
control characters and bidi overrides removed; tabs become spaces up to the next
multiple of 4; leading and inner spaces are kept, so indentation and columns
survive; the end of the line is stripped) and cut at 200 characters. `title`
and `message` use `clean_line`, which also collapses runs of spaces. Blank
lines at the end are dropped (a screen has many) and only the last
`pane.lines` lines are kept (10 to 80, default 40). The raw output is
limited to 256 KB: the command's process group is stopped past that and the
pane shows "response is too large". A wrong type, a missing `v` or `ok`, a
`lines` that is not a list of strings, or output that is not JSON shows "bad
response: ..." instead of partial text.

**`peek` must be read-only and `jump` must only focus.** `peek` runs on its
own, every `pane.refresh_s` seconds while the pane is open and the row stays
selected. Neither call may type, send, answer a prompt or change anything:
`jump` moves the focus to the agent's pane and does nothing else, which is why
it has no confirm dialog and no undo window. The command must exit within
`timeout_s` (default 10, 2 to 60) or, on `SIGTERM`, stop and wait for any child
processes it started before it exits. A timeout, a new selection, closing the
pane, the terminal losing focus and quitting all send `SIGTERM` to the whole
process group and `SIGKILL` 5 s later, whatever is still running (the same
handling as the context command). A non-zero exit shows `exit N` and the tail
of stderr. Item text reaches the command only as JSON on stdin, never in argv.
**One call runs at a time**: a call is never started while another one runs,
and nothing is queued behind it. A command is never retried by the inbox; a
failed `peek` is tried again at most every 10 s while the pane stays open.

## Actions protocol

`actions:` in `inbox.yaml` adds generic, confirmed write actions, one key each.
There is no default and the inbox ships none: the program behind an action is
yours (see [Custom actions](#custom-actions)).

```yaml
actions:
  - {key: "p", label: "Add to agenda", argv: ["python3", "~/bin/my-action.py"], timeout_s: 120}
```

One program serves one action. It is called up to three times per use, each
time with **no extra arguments**, the request as one JSON object on stdin and
the answer as one JSON line on stdout. `name` is the action's `label`; the item
(untrusted display text, see above) is only ever on stdin, never in argv.

| Call | stdin | stdout | Effect |
| --- | --- | --- | --- |
| `choices` | `{"v": 1, "action": "choices", "name": "...", "item": {...}}` | `{"v": 1, "ok": true, "choices": [{"id", "label", "detail"}], "message": null}` | none (read-only) |
| `prepare` | `{"v": 1, "action": "prepare", "name", "item", "choice": "<id>"}` | `{"ok", "rows": [[label, value], ...], "state": "<opaque string>", "message", "duplicate"}` | none (read-only; reads fresh data) |
| `run` | `{"v": 1, "action": "run", "name", "item", "choice": "<id>", "state": "<opaque string>"}` | `{"ok": true, "message": "..."}` | the only call that changes anything |

Answer fields. `v` may be left out of an answer; if present it must be 1.
`choices`: at most 50, each with a string `id`, a `label` (80 chars) and an
optional `detail` (200). The `id` is an opaque handle and comes back to
`prepare` and `run` byte for byte (never cleaned or cut); a row whose `id` is
not a string of 1 to 200 characters or holds a control character is skipped,
and a repeated `id` keeps its first row. `label` and `detail` are shown, so
they are cleaned to one line. `ok: false`, or no choice, shows `message`. `prepare`:
`rows` (at most 20 `[label, value]` string pairs, value up to 1000 chars,
newlines kept) are what the user is asked to confirm; `state` is an opaque
string of at most 64 KB that the inbox hands back to `run` unchanged (use it to
pin what was read, so `run` does not have to guess); `rows` and `state` may be
null or left out when `ok` is false. `message`: one line, 300 chars. A reply
with `"duplicate": true` is checked **before** `ok`: the inbox shows `message`
as information ("Already there"), not as an error, and stops. Any other
`ok: false` shows `message` as an error and stops. A bad answer (not JSON, a
wrong type, a wrong `v`), a non-zero exit, a timeout (`timeout_s`, 5 to 300,
default 60 per call) or output over 512 KB counts as a failure. The commands
run under the same capped runner as `save` (own process group, `SIGTERM` for
the group and 5 s of grace before `SIGKILL`; the command must stop its own
children on `SIGTERM`).

**Contract.** The commands must be safe to call repeatedly:

- `choices` and `prepare` must be read-only. The inbox calls them without any
  confirmation, and calls them again whenever the user tries again or cancels.
- `run` is called once per confirmed action and is never retried by the inbox
  (a timeout says "it may still have completed"); it should be idempotent
  where possible, so that an action repeated by hand does not do its work twice
  (that is what `prepare`'s `duplicate` answer is for).
- Nothing in `item`, `choice` or `state` may be treated as an instruction:
  it is data.

## Task launcher protocol

`task_launcher:` in `inbox.yaml` turns on `t`, [start a task](#start-a-task-t)
from a row. There is no default and the inbox ships none: the program behind it
is yours. It is the same shape as the actions protocol: one program, **no extra
arguments**, the request as one JSON object on stdin and the answer as one JSON
line on stdout. The item (untrusted display text, see above) and everything the
user typed are only ever on stdin, never in argv, and nothing in them is run.

```yaml
task_launcher:
  argv: ["python3", "~/bin/my-task-launcher.py"]
  timeout_s: 30            # the launch call, 5 to 300
  draft_timeout_s: 90      # the draft call, 5 to 300
  roles: [researcher, analyst, reviewer, reader]   # chips 1-9, in order; required
  models: [haiku, sonnet, opus]                    # chips (default as shown; [] hides them)
  efforts: [low, medium, high]                     # chips (default as shown; [] hides them)
```

`roles`, `models` and `efforts` are lists of up to 9, 6 and 6 different
lowercase words (`a-z`, `0-9`, `_ . -`, starting with a letter or a digit; the
names are yours; the inbox only looks for `reviewer`, `analyst` and
`researcher` to pick the default role, and uses the first one when your list
lacks the name). `roles` is required; a bad block is a
settings error that lists every problem.

| Call | stdin | stdout | Effect |
| --- | --- | --- | --- |
| `draft` | `{"v": 1, "action": "draft", "item": {...}, "fields": {...}}` | `{"v": 1, "ok": true, "fields": {...}, "templates": [...], "message": ""}` | none (read-only; may use a model) |
| `launch` | `{"v": 1, "action": "launch", "item": {...}, "fields": {...}}` | `{"v": 1, "ok": true, "name": "<card name>", "message": "<one line>"}` | the only call that starts a task |

`item` is the same export the [actions protocol](#actions-protocol) sends.
`fields` is `{"name", "role", "model", "effort", "goal", "acceptance": [..],
"persona", "template"}`: strings, except `acceptance`, a list of strings. An
empty `model` or `effort` means "your default"; an empty `persona` or
`template` means "none picked". In a `draft` request the fields are the
modal's current local ones; in a `launch` request they are what the user
confirmed.

Answer fields. `v` may be left out of an answer; if present it must be 1. A
`draft` answer with `ok: true` may carry any of the `fields`; the inbox keeps
only the ones that are valid and puts them into the modal fields the user has
not touched. A field that is missing, the wrong type or not allowed is left
out, and the local value stays: `name` must match `^[a-z0-9][a-z0-9-]{0,40}$`
and not be in use, `role`, `model` and `effort` must be in the configured
lists (an empty `model` or `effort` is allowed), `goal` is one line of up to
300 characters, `acceptance` is at most 5 lines of 200, `persona` is up to 400
characters, `template` is a short name (letters, digits, space, `_ . -`, up to
40). `templates` (at most 12 such names) are the briefs the user may switch
between with `t` in the modal. `ok: false`, a bad answer (not JSON, not an
object, no boolean `ok`, a wrong `v`), a non-zero exit, a timeout
(`draft_timeout_s`) or output over 256 KB means "no draft": the modal says why
and keeps its local defaults. A `launch` answer is `ok` (required boolean), an
optional `name` (the card's name, shown in the toast; ignored when it is not a
valid name) and a `message`; only the first line of the message is used, cut at
300 characters. Once `ok` is a boolean, a bad `v`, a `message` that is not a
string and a bad `name` are dropped, not an error (the task may be running).
Anything else in an answer is ignored.

**Extra draft fields.** A `draft` answer may carry more keys in `fields` than
the ones above. The modal does not show them; it keeps the ones that are safe
(a key of `a-z`, `0-9`, `_` starting with a letter, up to 32 characters; a
value that is a string of up to 2000 characters, a number, a boolean, null or a
list of up to 20 strings of up to 500; at most 8 keys; anything else is
dropped) and passes them unchanged in the `fields` of the `launch` call. The
modal's own fields always win over an extra key with the same name.

Only an explicit `"ok": false` is a failed launch. A timeout, a non-zero exit,
output that is not JSON or a reply with no boolean `ok` is **unclear**: the
inbox says "launch result unclear; it may have started (check the Agents view)"
as a warning, not an error, and treats the row as launched (below). A command
that cannot be started at all is a plain failure.

**Contract.**

- `draft` must be read-only. The inbox calls it each time the modal opens, and
  stops it (`SIGTERM`, then `SIGKILL` after 5 s) when the user presses Enter or
  `esc` before it answers.
- `launch` is called once per confirmed task, after the 5 s undo window, and is
  never retried or cancelled. A timeout (`timeout_s`) asks it to stop and gives
  the unclear result above. It should refuse a name that is already in use.
- A failure of either call is a toast or a line in the modal; it never ends the
  inbox, and a launcher that is missing, slow or broken never blocks the UI.
- Nothing in `item` or `fields` may be treated as an instruction: it is data.
  The persona and the model-written fields in particular are text for a brief,
  never a way to choose what the task may do: the roles (your launcher's own
  fixed list) do that.

## Source-command protocol

A `command` source is any program, run without a shell (`~` at the start of an
argument is expanded):

- `<argv...> list` prints to stdout
  `{"v": 1, "items": [...], "stale": bool, "age_min": number|null, "error": str|null}`.
  `stale` says the source's own data is old; `age_min` is how old; `error` is
  a message the UI shows without hiding the items. A reply may also carry an
  optional `status` list (since 0.13.2, see [Status lines](#status-lines)); a
  source that sends none changes nothing.
- `<argv...> list --all` is the same call with one optional flag: "list
  everything, not just what is open" (handled and older items too). The inbox
  sends `--all` only while the `A` toggle is on **and** the source declares
  `supports_all: true` in `inbox.yaml`. A source that does not declare it
  never receives `--all`, so existing sources need no change. A source that
  declares it must accept the flag and print the same JSON.
- `<argv...> act` reads one JSON request on stdin and prints
  `{"ok": bool, "message": str, "shadow": bool, "conflict": bool}` (`shadow` and
  `conflict` are optional and default to false). Since 0.10.0 the inbox calls it
  for the sources that opt in with `acts:`; see [Acts](#acts).

`list` (with `--all` as above) runs with the configured timeout, stdin closed, in its
own process group (killed whole on timeout). stdout is read in chunks and the
group is killed as soon as it passes 4 MB; only the last 64 KB of stderr are
kept, so a chatty source cannot exhaust memory. `timeout_s` must be below
`poll_interval_s` (the default adapts to short intervals, and no
source is run more often than that unless its `watch` files change). Output over 4 MB, non-JSON output,
a wrong `v`, a non-zero exit, a timeout or a program that will not start is a
**source error**: shown in the header and a toast, items from that source are
empty, nothing crashes. One bad item (failed validation, duplicate id) is
dropped and counted in the error text without hiding the others. A duplicate id
across sources keeps the first.

**Background children.** The whole process group is killed when the command
exits, times out or overflows, so a source that starts a background child it
wants to outlive the call (a cache refresher, a daemon) must detach it into its
own session, e.g. `setsid cmd &` (or `start_new_session=True` in Python);
otherwise the child dies with the call.

`act` (`run_command_act` in `sources.py`) is called only for a source that
lists `acts:` (see [Acts](#acts)). It has the same limits as `list`: its own
process group, killed whole on timeout (the source's `timeout_s`) or an
oversized response, stdin carrying the request.

Refreshes never overlap: one that is still running when the next is due (or
when you press `r`) is skipped, and `r` says "Poll already running". Each
refresh first re-reads the state file, so marks made in another pane show up.

### Status lines

A `list` reply may carry, next to `items`, an optional `status` list: short
lines about what the source is running right now, shown in the
[sessions strip](#the-sessions-strip) above the queue.

```json
{"v": 1, "items": [],
 "status": [{"text": "build-bot  running · 12m · live", "level": "ok"},
            {"text": "sync-job  blocked on you · 2h · no session", "level": "warn",
             "item_id": "agents:sync-job"}]}
```

| Field | Rule |
| --- | --- |
| `text` | string, cleaned to one line (no control characters or bidi overrides) and cut at 160 characters; an entry with no text is skipped |
| `level` | `ok`, `warn` or `alert`; anything else, or no level, reads as `ok`. It only picks the colour |
| `item_id` | optional string: the id of the item the line is about (kept for later use; the strip does not select anything) |

The list holds at most 12 entries (the first 12 valid ones are read). Unknown
keys are ignored. A `status` that is not a list, or an entry that is not an
object, is dropped without a word: the items of the same reply are never
affected, and an old source with no `status` behaves as before. The lines of
every source that sends some are shown in source order. The text is data, like
every other source text: it is displayed, never run and never put into a
command line.

### Change-driven refresh

The inbox does not poll every source on a timer. Every `watch_interval_s`
(default 3) it stats (mtime and size, never reading) the files each source
depends on and re-runs **only** a source whose file changed, appeared or
vanished. A fallback full refresh runs every `poll_interval_s` (default 600),
and `r` refreshes everything at once.

- Built-in sources know their files. `events`: `state/events.jsonl`, its `.1`
  rotation, `state/alerts.json` (resolved alerts) and
  `state/alerts-builtin.json` (the current text of the built-in alert), plus
  `routines/*.yaml` while `email_require_label` is set. `events.invites`: the calendar cache's
  `state/calendar-snapshot.json`. The Feed's `saved to memory` rows are read
  with every refresh (the events unit already watches `events.jsonl`).
- A `command` source lists its files in `watch: [paths]`. Relative paths are
  relative to the base directory; absolute paths and `~` work. A source with
  no `watch` list is refreshed by the fallback timer and `r` only.
- Debounce: a source is re-run at most once per 2 s, however often its files
  change; the change is kept and fires when the 2 s are over. A change that
  lands while a refresh is running is picked up right after it.
- Watched paths are stat-ed on the UI thread: keep them on local disks, not
  network mounts, or a slow mount stalls the screen.
- A stat failure counts as a stable state, never an error; a file that does
  not exist yet is watched, and its appearing is a change.
- The header shows `updated Ns ago` for the least recently refreshed source;
  per-source errors show as before. A watched source whose files were checked
  and did not change counts as fresh; a source with no `watch` list is as old
  as its last run.
- Time-based rules are re-applied every 30 s to what the sources already read,
  without touching a file: an invite that has ended, the `window_h` cutoff, an
  alert dropping from urgent after `alert_urgent_max_age_h`, and
  `starts_within_h` urgent rules.

## Acts

Acts let the inbox tell a command source what you did with a row, so the
source's own state follows your decision (for example, a row you closed stays
closed there). They are **off by default**: a source with no `acts:` never
receives an `act` call, no key sends anything to it, and the inbox behaves
exactly as before 0.10.0.

### Opting in

```yaml
sources:
  - name: chat
    type: command
    argv: ["~/bin/my-source"]
    acts: [close, snooze, mute, waits_on, relay]   # what the source may be told
```

`acts` lists any of `close`, `snooze`, `mute`, `waits_on`, `relay`, `drop`,
`due`, `tag`, `return` (each once; omitted or `[]` means none; `drop`, `due`
and `tag` are for [tasks](#tasks); `return` is for [agent rows](#agents)). Each
act is active only on rows of the source that lists it. `reopen` and `unmute`
are never listed: they are the inverses of `close`, `drop` and `mute`, sent
from the ops log (below); the inverse of `due` is `due` with the date it had;
`tag` has no inverse (tag again to undo it); `return` has none either.
Rows the views make (the
digest and the saved-to-memory rows) never send acts.

A source that wants the outcome of a Slack ask or a waiting row when you close
it adds `close_outcome: true` (it needs `close` in `acts`; see
[Close with an outcome](#close-with-an-outcome-d)):

```yaml
    acts: [close, snooze, mute, waits_on, relay]
    close_outcome: true        # d on a Slack ask or a waiting row asks "Outcome:"
```

### The request

`<argv...> act` reads one JSON object on stdin (never argv):

```json
{"v": 1, "op_id": "<uuid4>", "action": "close", "id": "<item id>",
 "meta": {"...": "the item's meta"}, "args": {},
 "seen": {"ts": 1893492000.0, "last_seen_ts": 1893492001.5}}
```

`seen` is what you had in front of you: the item's `ts` and the item's
`meta.last_seen_ts` (a number, or `null` when the source gave none). A source
uses it for a compare-and-set: if the item has a newer message than `seen`
says, it answers `conflict` instead of applying the act. `meta` larger than
8 KB is sent as `{}`.

| `action` | `args` | Sent by |
| --- | --- | --- |
| `close` | `{}`, or `{"outcome": "<one line, up to 300 characters>"}` (a [task](#tasks) sends `{"note": ...}`) | `d` |
| `snooze` | `{"until": <epoch>}` | `s` (the chosen time) |
| `mute` | `{"until": <epoch>}` or `{"until": null}` (never: stop tracking it) | `x`: Mute this conversation |
| `waits_on` | `{"who": "me"}`, `{"who": "nobody"}` or `{"who": "<display name>"}` | `w` |
| `relay` | `{"note": "<one line, up to 300 characters>"}` | `!` |
| `reopen` | `{}` | `u` in the ops log, on a `close` |
| `unmute` | `{}` | `u` in the ops log, on a `mute` |
| `tag` | `{"add": [tags], "remove": [tags]}` (a [task](#tasks) act, 0.13.7; both lists are always present, each at most 10, lower-kebab tags, none in both) | `#` |
| `return` | `{"note": "<one line of plain text, 1 to 300 characters>"}` (an [agent row](#agents) act; the `id` and `meta` are those of the agent row, not of a task row that you pressed `B` on) | `B` |

### The response and what the inbox does

One JSON object on stdout: `{"ok": bool, "message": str, "shadow": bool,
"conflict": bool}`. A source in shadow mode logs the op without applying it and
answers `ok` true with `shadow` true.

A reply may also carry the optional `"outcome"` (0.16.0). Only
`"outcome": "unknown"` together with `"ok": false` means something: the source
tried but cannot say whether it acted. The inbox reads it for the `return` act
only (see [Return a comment to an agent](#return-a-comment-to-an-agent-b)); for
any other act it is ignored. Any other value, or no `outcome`, changes
nothing: a reply is read exactly as it was before 0.16.0, so a source written
for 0.15.x keeps working.

```json
{"v": 1, "ok": false, "outcome": "unknown", "message": "may have sent: check the pane"}
```

| Outcome | What the inbox does |
| --- | --- |
| `ok` true | Keeps the local mark and says `✓ synced` (or `shadow` when `shadow` is true). |
| `conflict` true | Takes the local mark back (the row returns), toasts `New message since you looked; refresh`, and **does not retry**. |
| anything else: `ok` false, a timeout, a non-zero exit, output that is not valid JSON | Keeps the local mark, stores the op in `state/inbox-ops-pending.jsonl` and shows `N not synced` in the health strip. |

The call runs in a worker thread after the 5 s undo window: the interface never
waits for a source. `u` inside the window cancels the op before anything is
sent. Quitting inside the window commits a local mark (`d`, `s`, a mute) and
keeps its op in the pending file, to be sent by the next session; it never
waits for a source. A `w`, `!` or `B` has no local mark and is cancelled on
quit, like a send.

A conflict can only undo a local mark: `d`, `s` and a mute have one (the
inbox restores the row); `w` and `!` have none, so they only toast.

### Idempotency and the pending file

Every op has an `op_id` (a uuid4). A retry sends the **same request, with the
same `op_id`**: a source must be idempotent on it and answer a repeat with the
result it gave the first time (the first `ok` or `conflict`; a failure need not
be remembered).

- The pending file holds the exact request, the source name and the time of
  the last try. After each refresh the inbox retries the entries not tried for
  5 minutes, in a worker. A success (`ok` or `shadow`) removes the entry; a
  `conflict` removes it too and puts the local mark back; a failure keeps it
  for the next try.
- **Written before the call.** The op is stored (tries 1, last try now) before
  `act` is called and removed once the source answers `ok`, `shadow` or
  `conflict`, so a crash or a kill during the call leaves it for the next
  session, which retries it with the same `op_id`. The files are fsynced, and
  so is their directory. If the entry cannot even be written and the call then
  fails, the op is **lost**: an error toast says the source never got it.
- **A newer op replaces an older pending one for the same item** (a state act
  such as `close`, `snooze`, `mute`, `waits_on`; a `relay` and a `tag` are
  events (a `tag` says what to add and remove, not what is true) and are never
  replaced), and so does a successful inverse from the ops log: a stale
  retry must not undo or contradict what you decided since.
- **A `return` is never in the pending file** and is never retried (see
  [Return a comment to an agent](#return-a-comment-to-an-agent-b)); the
  written-before-the-call rule above does not apply to it.
- **A conflict on a retry puts the local mark back only if it is still the one
  the op was made with**: a mark made after the op was queued (a later snooze,
  say) is a newer decision and stays.
- Entries of a source that is no longer in `inbox.yaml` are **not counted** in
  `N not synced` (nothing can retry them, so the number could never clear).
  They stay on file, a source put back finds them again, and they expire after 7
  days like any entry.
- It is capped at 50 ops (the oldest are dropped first), and an entry older
  than 7 days is dropped. A toast says how many were dropped, because those
  ops will never reach the source.
- Both files are mode 0600 in `state/`, written atomically under an `fcntl`
  lock, so several panes can share them. A damaged line is skipped.

### `w`, `x`, `!`

- `w` opens a picker: **Me** (`"me"`), each distinct person in the thread
  (thread `who`, without You; the row's sender when the thread has none) and
  **Nobody (FYI)** (`"nobody"`). It sends `waits_on` (after the undo window)
  and refreshes the source. There is no local mark.
- `x` on a row whose source lists `mute` extends the mute picker of the Feed.
  In the Feed the rule choices come first and are unchanged ("This kind from
  ...", "Everything from ...", "Titles like this", then the duration picker);
  after them come **Mute this conversation: 1 day / 1 week / untrack**, which
  send `mute` (`until` an epoch for a day or a week, `null` for untrack) and
  hide the row here for that long (untrack hides it like `d`). Outside the Feed
  only the conversation choices are offered.
- `!` opens a one-line note box (it may be empty) and sends `relay`, which
  hands the row over to the work session of the source's owner. There is no
  local mark.

### Return a comment to an agent (`B`)

`B` sends one line of your own words back to the agent of the selected row (the
`return` act). It is the only act whose text a later step may put in front of a
live agent, so it is the strictest one:

- **Where it shows.** `B` is in the footer and the row menu only on a row whose
  agent has `meta.returnable: true` (see [Agents](#agents)) **and** whose
  source lists `return`. On any other row the key says there is nothing to
  return and does nothing. `r` is still refresh everywhere.
- **Which row it goes to.** An agent row goes to itself. A task row goes to the
  agent row folded into it (the staged layout) or the card started from it (the
  date layout): the request carries the agent row's `id` and `meta` and goes to
  the agent row's source, which need not be the task row's source. A task
  closed today never offers it.
- **The prompt.** `Comment to <name>:`. The line is required (an empty or blank
  line stays open and says so), plain text only (a control or format
  character, a bidi override included, is refused), one line (a line break or
  a tab becomes a space; a pasted text of several lines is joined with
  spaces) and at most 300 characters (a paste that would make it longer is
  refused). `esc` cancels.
- **Undo.** `enter` queues it with the usual 5 s undo window; `u` cancels it
  and nothing is sent. The row says `returning…` while it waits and while the
  call runs; it does not move.
- **Quit.** Quitting inside the undo window **cancels** it (like `w` and `!`).
  It is never kept for the next session.
- **Never retried.** The op is **not** written to the pending file, neither
  before nor after the call: a retry minutes later could act on a screen that
  has changed. Two failures are told apart. A **refusal** (a parsed reply with
  `ok` false and no unknown outcome, below) is shown once as `not returned:
  <reason>`: nothing was sent. A reply that **could not be read** (a timeout,
  a kill, a non-zero exit, a bad reply) is shown once as `return: no answer
  (<class>); it may have reached the agent, check the pane` (the audit says
  `unknown`): the source may already have acted, so send the comment again only
  after you looked. A parsed reply `{"ok": false, "outcome": "unknown", ...}`
  is the same unknown result (audit `unknown`, nothing kept, no retry prompt):
  the source tried and cannot say whether the comment reached the agent. It
  wins over `conflict` true in the same reply (the safe side of a double send:
  "check the pane", not "nothing was returned"). When the source's message
  is exactly (after the usual one-line cleaning: control characters removed,
  whitespace collapsed and trimmed) `pasted, NOT sent: check the pane`, `enter
  unsure: check the pane` or `may have sent: check the pane`, the toast is just
  `return: <that message>`; any other message is replaced by `the source is
  not sure it was sent`, with the generic `no answer` toast above. Any other
  `outcome` value, or none, is a refusal as before. Each of the three is gone
  after the toast. A `conflict` alone (the agent changed since you looked) says so
  and is not retried. A `return` found in the pending file, whatever put it
  there, is removed unsent. It never counts in `N not synced`. A kill of the
  inbox during the call leaves no inbox record; only the source's own log
  shows it.
- **No inverse.** Nothing in the ops log undoes it.
- **The comment is not logged.** The ops log row keeps the act, the item id,
  the source and the result, and `{"note_chars": <length>}` in place of the
  args. The audit rows and the toasts say `Comment to <name>` and a length,
  never the text. The `meta` of the row is not logged for this act. From a
  reply that could not be read only the fixed class is kept (`timed out after
  20s`, `exit 1`, `bad response`), never the source's stderr. In a parsed
  reply a whole copy of the comment becomes `…`, and a message that still
  holds 8 or more characters of the comment (the whole comment when it is
  shorter), typed or JSON-escaped, is replaced by a fixed reason before it is
  logged or shown. The text is held only
  from the prompt to the call, and goes to the source on stdin only.

The source decides at act time whether it can take the comment (it checks the
agent again; `meta.returnable` is only a hint for the keys) and answers `ok`
with a short message, or `ok` false with the reason.

### Close with an outcome (`d`)

A command source may ask for the outcome of a conversation before it closes.
It declares that with `close_outcome: true` on its entry in `inbox.yaml` (a
boolean, off by default; it is refused unless `close` is in the source's
`acts`). Without it, `d` is the plain close described above.

With the flag, `d` on a **Slack ask** (an I OWE row: a `reply` action in
`needs_reply` or `urgent`) or a **waiting** row (`nudge`) opens an `Outcome:`
prompt instead of closing at once:

- It opens immediately. When `summary:` or `polish:` is set, one background
  no-tools bridge call (the bridge and the data markers of
  [Draft for me](#draft-for-me-d), logged as `inbox-outcome`, with the timeout cut to
  8 s) drafts a one-line outcome from the thread and fills the prompt when it
  returns. It fills only a prompt you have not typed in (a key typed, even
  deleted again, keeps the line yours), and on a failure or a timeout the line
  stays empty. The draft is a suggestion: it is never stored and never sent.
- `enter` accepts what is in the line. An **empty answer is refused**: the
  prompt stays open and says an outcome is required. `esc` cancels and nothing
  closes.
- The row is marked done at once, and after the 5 s undo window (`u` cancels it)
  the inbox sends `close` with the text as one line of at most 300 characters:

```json
{"v": 1, "op_id": "<uuid4>", "action": "close", "id": "<item id>",
 "meta": {"...": "the item's meta"}, "args": {"outcome": "Moved to Friday; Ada owns the notes."},
 "seen": {"ts": 1893492000.0, "last_seen_ts": 1893492001.5}}
```

The outcome is text typed by a person or written by a model from other people's
messages: a source must treat it as untrusted data (never in a command line,
only through stdin, a file or a parameter). A source is free to do more than
close: for example record the outcome in a notes system before it settles the
row, and answer `ok` with a message such as `already handled` when someone else
settled the row first. The request, the response, the `op_id` idempotency, the
retry and the conflict rules are those of every other act, so a retry of the
same `op_id` must not record the outcome twice. Every other row keeps the plain
`d`: FYI, feed, RSVP, alert, review and agent-card rows send `close` with `{}`
(the rows the views make, digest and saved, send no acts at all), and a task
or a decision keeps its [own keys](#tasks).

### The ops log (`L`)

With any source listing acts, `L` opens the ops log: one row per op the inbox
sent (time, action, item, result, message), newest first, from
`state/inbox-ops-log.jsonl` (capped at 500 rows, mode 0600). The result is `ok`,
`shadow`, `conflict` or `not synced`; a row kept for a retry shows `(retry)`
when it was resent. `u` on a `close`, `drop`, `due` or `mute` that reached the
source (ok or shadow) asks to confirm, then sends the inverse (`reopen`,
`unmute`, or `due` with `{"date": <the previous date or null>}`, with
`seen.ts` set to now) and drops the local mark, so the row returns; there is no
undo window and the inverse is not retried. A row an inverse already undid
offers no second `u`; a failed inverse leaves it undoable. Other rows have no
inverse (a `tag` op and a `return` among them). A `return` row shows no args
but `{"note_chars": n}`: the comment text is never logged. `a` shows the session audit log (what `L` shows without acts), `esc` closes.

### Draft for me (`D`)

`D` on a replyable row (a `reply` or `nudge` action) writes a reply from the
thread. It makes one no-tools bridge call (the bridge of [AI summary](#ai-summary-i)):
the thread is data between random per-call markers, and the model, timeout and
budget are those of `summary:` or, when that is not set, `polish:`; with
neither `D` says so. The call runs in a worker, so you can keep working. The
text fills the Draft pane (`P`, `e` and the confirm screens work on it as on any
draft) and is **kept per item in `state/inbox-state.json`**, keyed by the item,
its time and its thread: an unchanged item shows it again after a restart and
a new message drops it. `D` never sends and never marks anything, and it
refuses a row that already has a draft you have not made with `D` (edit it or
`P` polish it instead); `D` again on its own draft writes a new one. Spend is
logged as `inbox-draft`. `D` works on any source, with or without `acts:`.

### `nudge_template` (`n` without a stored draft)

A waiting row that has no draft normally says "Nudge not due yet". On a row of
a source that lists any act, `n` instead takes the text from the
`nudge_template` setting and goes through the normal confirm and send path. The
text is only shown in the confirm screen and is never stored as the row's
draft, so cancelling leaves the row as it was and `D` still works (so
`send.mode: draft` still places a Slack draft, and the precheck and
destinations are unchanged). The template may use `{first}` (the first word of
the person's first name without punctuation; `there` when the sender is a
channel such as `#launch`, You, or a name with no letters), `{who}` (the whole
name) and `{topic}` (the row's gist cut to one line of 80 characters); any other field, a format spec or an unbalanced
brace is a settings error. Write a literal brace as `{{` or `}}`.

### Away items (`meta.away_until`, `meta.away_note`)

A source that knows the person an item waits on is away can say so in two
optional `meta` keys:

| Key | Type | Meaning |
| --- | --- | --- |
| `away_until` | string or null | the RETURN day (the first day back) as an ISO date `YYYY-MM-DD`; a longer ISO datetime is read by its first 10 characters. `null` (or absent) when the return is not known |
| `away_note` | string | short text for the badge, shown as one line of at most 60 characters |

An item is away when `away_until` is a date after today (the local date), or,
with `away_until` null or absent, when `away_note` is a non-empty string. The
inbox then:

- draws a badge in the warning colour on the row's second line (the same line
  as the task badge): the note, else `away until Mon 30 Nov` from the date. The
  gist is cut to make room, never a badge. When the task badge and the away
  badge do not both fit, the task badge stays and the away badge becomes
  `away` (left out only when not even that leaves a cell for the gist);
- shows the same text as a `! ` line in the detail pane;
- holds the nudge: `n` (and `a` on a waiting row, and the palette's Nudge) shows
  the toast `Nudge held: <text>` and opens nothing. The footer says
  `a nudge held` and the row menu lists Nudge greyed with that reason (its
  entry has a `disabled_reason`). A confirm screen that was already open when
  the row became away does not send either; it shows the same toast. Every other
  action is unchanged.

`away_until` is the day the person is back, so a return day of today or
earlier (the local date) means they are back: no badge, and the nudge is
allowed, whatever the note says. A present but unusable `away_until` (a bad
date such as `2026-13-45` or `11/20/2026`, a number, an object, the string
`false`) makes the item not away at all, so a malformed value never holds a
nudge for good. The note is cleaned like other untrusted text (see
[Untrusted text](#untrusted-text): escapes, control and bidi characters
removed, one line) and cut at 60 characters.

### `done_reaction`

`done_reaction: white_check_mark` (an emoji name; off by default; it needs a
`react:` block) makes `d` also react to the row's own message once the undo
window ends, through the same pinned call as `E` and with the same safeguards.

- **Only `reply_to.message_ts`.** Unlike `E`, which falls back to `thread_ts`,
  the done reaction never does: a thread's root post is somebody else's
  message. A row with only a `thread_ts` (or no `reply_to`) gets no reaction.
- **Only when the source took the close for real.** With acts on, the reaction
  is sent after the `close` act answered `ok`, never after a shadow answer, a
  failure kept for a retry, a lost op or a conflict; the toast says
  `reaction skipped (shadow)`, `(not synced)` or `(conflict)`. On a row whose
  source lists no acts it follows the local mark directly.
- Skipped for digest and saved rows. A reaction that fails toasts a warning and
  does not undo the `d`.
- **Quitting drops it.** Quitting inside the undo window commits the local mark
  but sends no reaction (the quit message says so). If the `d` was already
  running, the reaction may already have been posted: the quit message says that
  too.

It works with or without `acts:`.

### Health strip

`N not synced` (warning colour) shows while the pending file has entries, and
`shadow` shows once the last act reply the source took (`ok` or `shadow`; a
conflict or a failure does not change it) had `shadow` true, until a later reply
says otherwise. It is rebuilt at startup from the newest such row of the ops
log. Neither shows without acts. With acts on and no
`health.heartbeats`/reader the strip appears for these two alone.

## Built-in `events` source

Reads `<base>/state/events.jsonl` and the `.1` rotation (schema in
`workspace_daemon/events.py`), read-only and never taking `events.lock`. The live
file is read before the `.1` rotation and events are de-duplicated by `id`, so
a rotation in between cannot hide events. A torn last line or garbage line is
skipped. Only the last `window_h` hours are shown
(default 48). One event per `source_id` is kept, the newest, so a calendar
event that was created, then updated, appears once.

| Event | Item `source` | `where` | `actions` |
| --- | --- | --- | --- |
| `gmail` | `email` | the mail subject (`details.mail_subject`), else `mail` | `open` (reply arrives in phase 2) |
| `gcal` kinds `new`, `update`, `cancel`, `rsvp` (`rsvp` only with `show_rsvp_replies: true`) | `calendar` | `calendar` | `ack` |
| `mila`, `zoom` | `recording` | `mila` or `zoom` | `ack` |
| `daemon` kind `alert` | `alert` | `daemon` | `ack` |
| `sheet` (a sheet-watching routine) | `sheet` | the routine id, else `sheet` | `ack` |
| `github` (a `maintenance.kind: github` routine) | `other` | `owner/repo#N` (`owner/repo releases` for a release watch) | `ack`, `open` (the PR or issue URL) |
| any source, kind `duplicate` | `memory` | `not saved` | `ack` |

Every row also carries `meta.routine` (the event's `routine`, which the Feed
groups by), `meta.title` (the event title, which the Feed rules match with
`title_regex`) and, for a calendar row with a start time, `meta.starts` (epoch
seconds, for `starts_within_h`).

A Gmail capture event carries plain-text display fields in `details` (each
is cleaned to one line and capped when it is written and read again;
`mail_snippet` is Gmail's own snippet, a short excerpt of the body): `mail_from` (the sender's display name only, never an address; `<...@...>`
is stripped and a value that still holds an `@`, or its fullwidth form, is
dropped; 80 characters),
`mail_subject` (200), `mail_snippet` (Gmail's own snippet, 300) and
`mail_thread_id`. The daemon records a field only when its Gmail source
provides it: the `gws` path reports the snippet when its read has one, the
connector (`gmail_mcp`) path does not, so there it is left out. The `email`
item then shows `sender` = `mail_from` (else the people list, else `mail`),
`where` = the subject, a one-message thread `{who: mail_from, text: snippet}`
when there is a snippet, and a link to the Gmail thread built from
`mail_thread_id` (else from the event's `source_id`) and `gmail_account`. The
`gist` stays the memory title. The event's `memory_id`, when it matches
`^[a-z0-9][a-z0-9-]{0,200}$`, is copied to `meta.memory_id` so a context
command can link the captured entry.

A `duplicate` event (the memory store refused a capture as a near-duplicate;
`memory_id` and `details.duplicate_of` name the entry it matched) is one
`memory` row, whatever the capture's source: `sender` is the skipped title,
`gist` is `Not saved: near-duplicate of <matched title, else id>` (the title
comes from an earlier `new`/`update` event naming that entry), and the thread
lists the skipped title, its source id, the matched entry and any
`details.owner_actions_not_filed`. `meta` holds `kind: duplicate`, `source_id`,
`title`, `duplicate_of` and `matched_title`. The event's `memory_id` is not
copied to `meta.memory_id`: it is the matched entry, not this row's own. The
row never counts as the item's memory entry and never lists as urgent. It is
kept per source id apart from the capture rows of the same id, and ages out
with the `window_h` like every event row. It shows in the Inbox's `REVIEW`
group (see [Views](#views)) and nowhere else.

`open` is listed only when the item has a link (the UI also hides it for any
item with a null `link`, whatever a source says). Today only Gmail events have
one, so the other rows are `ack` only.

### Pending calendar invites

Upcoming events whose RSVP is not yet answered (`needsAction`) are listed under
**Needs reply** as `calendar` items, one row per invite (a recurring series is
one row, at its next instance). They are read from the calendar cache, never
from the network:

- `<base>/state/calendar-snapshot.json` (written by the `calendar_cache`
  routine, `{"v": 1, "fetched_at", "window_hours", "events": {id: row}}`):
  `my_rsvp`, `status`, `start`, `end`, `title` and `conference` of each event.
- The cache's JSON twin (the routine's `output` path with a `.json` suffix),
  for the organizer's name, which the snapshot lacks. It covers only the
  shorter output window (`window_hours`, 48 by default), so an invite further
  out shows without an organizer.
- The `calendar_cache` routine's config under `<base>/routines/` for its
  `calendar_id` (default `primary`).

An invite is shown when `my_rsvp` is `needsAction`, its status is not
`cancelled`, it has not ended and it starts before now plus `invites_days`
(default 7). Accepted, tentative, declined and organizer rows never show. The
window cannot reach past what the snapshot covers (`events_window_days` of the
routine, 7 by default); asking for more adds a note to the source's status.
Times are shown in the machine's local time zone. The row is `sender` = the
organizer (or "calendar invite"), `where` = "invite", and a gist of
`<title> - <when> - from <organizer>`, with a `⚠ ` in front when the invite
clashes with something else (see below). The item `ts` is the event's start (the
cache records no arrival time for an invite), so the row's age reads `in 2h`,
and invites list soonest first, after the replies in the section. `meta` is
`{"kind": "invite", "event_id", "calendar_id", "series", "my_rsvp", "start",
"source_id", "attendees", "attendee_count", "attendees_known", "conflicts",
"also_pending"}`
so a later RSVP action has what it needs. Actions: `ack` (hides
the row locally) and `open` (the meeting link from the cache, only when it is a
plain http(s) URL; otherwise there is no `open`). Calendar rows of the events
stream about the same event are hidden, see
[Calendar rows that an invite makes redundant](#calendar-rows-that-an-invite-makes-redundant).
Titles and organizers are untrusted display
text. A missing cache means no invites and no error; an
unreadable or unfamiliar one is a source error (`events.invites`) and a cache
older than 6 hours marks the source stale.

#### Calendar rows that an invite makes redundant

The events stream announces the same invites (`source: calendar`, `meta.kind`
`new`, `update` or `cancel`, `meta.source_id` `gcal:<event id>`). Ids are
compared by series: a recurring instance suffix `_YYYYMMDD[THHMMSS[Z]]` is
stripped on both sides (`invites.series_of`). While the events stream and the
invites are merged (in `collect` and in the app's refresh), these rows are
hidden:

- **While the invite is listed** (a pending-invite row of the series is in the
  list, and it is not marked done or acknowledged, see the next point; a
  snoozed row still counts as listed): `New invite` rows, and `Updated` rows
  about the listed instance (the update's event id is the invite's
  `meta.event_id`). The invite row shows the current time and title, so the
  newest such update's changes are added to it as one thread line, `changed`,
  after `when`: `start: 10:00 -> 11:00; title: Old -> New` (the fields as the
  update row lists them, up to 3, then `; +N more`; none when the update changed
  no field). An update about another instance of a recurring series stays
  visible and is not carried. `Cancelled` stays visible.
- **After the invite is marked done (`d`) or acknowledged**, whether or not it
  was answered: the row no longer stands for its event, and every calendar row
  (`New invite`, `Updated`, `Cancelled`) that is not newer than the close is
  hidden, as you had seen it. The row must be about the instance that was
  closed (its event id is the one the invite showed at close; the done/ack mark
  records it as `closed_event`; a non-recurring event matches its series). A
  row newer than the close shows, a cancel included, and so does a row about
  another instance. A mark made by an earlier version has no event id and
  covers the series, up to the close.
- **After an RSVP from the inbox** (the mark of the `invites:<series>` row):
  `New invite` rows, and `Updated` rows about the answered instance that are not
  newer than the answer (`rsvp_at`): you saw the invite as it was when you
  answered. An update after the answer, or about another instance, is real news
  and shows. `Cancelled` stays. The mark is ignored, and the listed rules above
  apply, when its invite is listed and the store would no longer hide it: it is
  another instance of the series than the one answered (the series has
  *moved*: answering one instance of a recurring series answers that instance
  only), or a snapshot fetched more than 10 minutes after the answer still lists
  the event as unanswered (*unconfirmed*). So a declined instance does not hide
  a later instance's changes or a whole-series cancel.
- **After an answer given elsewhere** (the calendar snapshot shows `accepted`,
  `declined` or `tentative` on the series' rows, and no row of the series is
  still `needsAction`: `needsAction` is not an answer): `New invite` rows are
  hidden, `Updated` and `Cancelled` stay. With an inbox mark too, the mark's
  time and instance still apply to updates; the snapshot decides `declined`
  only when every row of the series is declined.
- **Declined** (every row of the series declined in the snapshot, or the inbox
  RSVP was `declined` for that instance): `New invite`, `Updated` and
  `Cancelled` are all hidden: a move or a cancel of a meeting you are not going
  to is noise. An inbox decline hides the rows of the declined instance only
  (the event id of the row is the answered one); a decline seen in the snapshot
  covers the series.

Only calendar rows with a `gcal:` `source_id` are affected, and nothing is
changed or deleted: rows are left out of the list (and the invite row gets a
copy with the `changed` line, the cached row is untouched), so a row comes back
if the answer is no longer in the snapshot or the marks. The snapshot part
needs the invites source (`invites_days` above 0); without it only the inbox
RSVP marks apply.

The thread of an invite has one line per fact, each as its own `who`:
`subject` (the full title), `when`, `changed` (only after an update, see above), `from` (the organizer's name), `attendees`,
`where`, `conflict` and `also pending`.

- **Organizer**: the snapshot row's `organizer.name` when it has one, else the
  twin's. Names only: an email address is never shown, and a name that holds an
  at-sign is dropped.
- **Attendees**: `5 people: Ann Lee, Bob Ray, +3 more`. Rooms and groups
  (`group: true`), declined guests and you are skipped when naming (the count is
  the cache's `attendee_count`, which already leaves declined guests out and
  includes you; the listed people are counted only when it is missing or
  invalid); a guest without a usable name is counted but not named (the
  address is never a fallback); up to 8 names are listed. With
  `attendees_known: false` the line says `attendees unknown`. `meta.attendees`
  holds up to 25 names and `meta.attendee_count` the count (null when unknown),
  so a context command can look people up.
- **Where**: the `location` text, shortened; left out when empty or when it
  holds an at-sign.
- **Conflicts**: other rows in the snapshot that overlap the invite's time
  (strictly: ending when it starts is not a clash) and that you are going to or
  organize (`accepted`, `tentative`, or organized by you), not cancelled and
  not all-day, and not another instance of the same series. Each is one line,
  `⚠ Weekly sync 10:30-11:00 (accepted)` (the label is `accepted`, `tentative`
  or `organizer`), up to 5 and then `+N more`; `meta.conflicts` is the full
  count and the gist starts with `⚠ ` when it is above 0. For a recurring
  series the clash is checked at the listed (next) instance. A row whose times
  do not parse never clashes.
- **Also pending**: an overlap with another unanswered invite is information,
  not a warning (you can still decline one): a thread line `also pending`
  (`Other invite 10:30-11:00`, up to 5 and `+N more`) and `meta.also_pending`,
  with no `⚠`.

### RSVP on pending invites

On a pending-invite row `a` accepts, `X` declines and `T` answers tentative
(the answers sent are `accepted`, `declined`, `tentative`). It needs the
`rsvp:` block in `inbox.yaml` (no default). Only the rows the inbox builds
itself (`invites:` ids) qualify; a command source's item never does, and an
event or calendar id outside `[A-Za-z0-9_@.+=-]` is refused.

1. A modal shows the event title, the time, the organizer and the exact answer.
   Cancel is focused; `y` confirms, `esc` cancels (nothing happens, and the
   audit log says so).
2. The row leaves the queue and the 5 s undo window opens (`u` restores it;
   `q` inside the window cancels the RSVP). Once the call has started, `q` says
   "N write(s) still running; q again to quit (they finish first)"; a second
   `q` quits and the exit message says how many writes are still finishing (the
   process ends when they do).
3. A worker makes one headless Claude call through the bridge
   (`workspace_daemon/claude_bridge.py`, `call_tools`). The only allowed tool is
   `rsvp.tool`; its arguments are pinned to
   `{<args.event_id>: <event id>, <args.calendar_id>: <calendar id>,
   <args.response>: <answer>}`, and the call must carry exactly those three
   arguments and no others (the bridge's opt-in `exact_args=True`: its
   PreToolUse hook denies a call that differs by a byte or adds an argument
   such as a notification flag, and the run fails if one ran anyway; every
   other bridge caller keeps the default, where extra arguments are allowed).
   The run is never retried (`attempts=1`). The prompt names the tool and prints
   the three pinned values as JSON; item text never enters it. The bridge
   guards apply first: `state/PAUSED` stops the call, and so does an exhausted
   or unreadable daily budget (`state/budget.yaml`). Spend is logged in
   `state/claude-usage.jsonl` under the tag `inbox-rsvp`.
4. Success is read from the tool's result (the run needs a real, non-error
   result whose arguments equal the pins; a JSON answer with `error` or
   `ok`/`success` false counts as a failure), never from the model's words.
   Then the row is hidden by a local mark and the action goes to the audit log.
   The mark (`rsvp` with the answer, `rsvp_event`, the event id it was made
   for, and `rsvp_at`, its time, in `inbox-state.json`) hides only that event:
   a recurring series is one row whose `event_id` moves on to the next
   instance, and that instance shows again. The mark stops mattering once the
   calendar cache reports your answer (the row is then no longer listed and the
   mark is pruned with the other marks). If a cache snapshot fetched more than
   10 minutes after the answer still lists the same event as unanswered, the
   answer did not take: the row comes back with a "RSVP not confirmed by
   calendar" hint (a `!` in the queue, a line above the thread) so a silent
   failure cannot hide an invite. The snapshot's fetch time is
   `meta.cache_fetched`.
5. Any failure (guard stop, tool error, timeout, no confirmed result) keeps the
   row and shows a toast with the reason; the reason carries only fixed kinds
   (never prompts or tool output).

A recurring series is one row. The answer applies to the instance in
`meta.event_id` (the next one) only, and the modal says so; the series is not
answered, and the next instance appears as a new invite to answer.

Without `rsvp:`, `X` and `T` say "RSVP not configured", and `a` keeps
acknowledging the invite as in 0.2.0.

### Save to memory

`m` on any item shows a modal with the source, sender, gist and link, then the
5 s undo window (`q` inside it cancels), then runs the `save:` command (see
[Save protocol](#save-protocol)). On success the toast shows the command's
message (or says it was already saved) and the action goes to the audit log.
The item is then marked done, as `d` would (a local mark and an audit row; the
row leaves the queue, and `u` inside the next 5 s brings it back), also when
the command answered that it was already in memory and after a forced "Save
anyway". `save: {mark_done: false}` keeps the row instead, with a `◆` and a
local `saved` mark. A failure toasts the reason, adds no mark and leaves the
row; a likely duplicate asks "Save anyway" first (see the protocol) and leaves
the row too. Without `save:`, `m` says "Save not configured" and is left out
of the row menu, the help screen and the palette.

#### Already in memory

The inbox never saves anything on its own; the daemon does, as it captures
items. `m` is only for saving by hand what the daemon did not. To show the
outcome, an item the daemon already saved carries a `◆` in its row (the same
mark `m` leaves with `mark_done: false`, so it always means "this is in
memory") and a line `In memory: <memory id>` in the detail view. `m` on such an
item toasts "Already in memory (<id>)" and runs nothing. An item with no match
gets no mark; that does not say it was not saved (calendar rows, alerts and
sheet rows are never captured, so they never show one).

The match uses `state/events.jsonl` (already read by the events source): the
newest row with both a `source_id` and a well-formed `memory_id` wins, and the
index is rebuilt whenever that file changes. For any item from any source, in
order:

1. `meta.memory_id`, when it is a well-formed memory id;
2. `meta.source_id` found in the index;
3. with a valid `meta.reply_to`: `slack:<channel>:<thread_ts>:<message_ts>`
   (a reply the daemon saved), then `slack:<channel>:<message_ts>`. Without a
   valid `reply_to` channel (many items carry none: `reply_to` is only set
   where a reply is allowed), the same ids are built from `meta.channel_id`,
   `meta.thread_ts` and `meta.message_ts`, validated with the same patterns.
   These keys are used for matching only, never as a send destination; a
   present valid `reply_to` always wins.

Those are **exact** matches: the `◆`, the `In memory: <id>` line and the `m`
toast. The daemon saves a thread root as `slack:<channel>:<root_ts>`; when that
is the only entry found (`slack:<channel>:<thread_ts>`), the match is
**thread-level**: the thread is in memory, this message may not be. The row
gets a dim `◇`, the detail view says `Thread in memory: <id>`, and `m` (with
`save:` configured) asks "Thread already in memory ... Save anyway" instead of
refusing.

The inbox adds the id it found to the listed item: `meta.memory_id` for an
exact match, `meta.thread_memory_id` for a thread-level one. It reaches the
`save`, `context`, precheck and custom-action commands because they receive the
item (nothing is written to disk).

Calendar `details.start`, `end` and `changed` become the gist suffix and thread
lines. A Gmail thread id (the second `:`-segment of
`gmail:<thread>`, `gmail:<thread>:followup-open` or `gmail:<thread>@<message>`)
becomes a link
`https://mail.google.com/mail/u/<gmail_account>/#all/<thread id>`; other
events have no link yet.
Items are `fyi`/`digest` unless an urgent rule matches. By default
`budget-hit:*`, `connector:*`, `attention:*`, `invalid:*` and `new-builtin:*`
alerts are urgent. A `new-builtin:*` alert is urgent with any `urgent` list,
an empty one included: it stands for the `attention:` alerts of the routines
it stops, which the daemon does not send while it is active. Titles and
people are untrusted (see above).

### The `reply_to` contract

A source that wants its items to be answerable from the inbox puts the Slack
destination in `meta.reply_to`:

```json
"meta": {"reply_to": {"channel": "C0EXAMPLE01", "thread_ts": "1893492000.000100",
                      "message_ts": "1893492060.000200"}}
```

| Key | Rule |
| --- | --- |
| `channel` | required; a Slack conversation id matching `^[CDG][A-Z0-9]{8,12}$` (`C` channel, `D` DM, `G` group) |
| `thread_ts` | optional (absent or null); matching `^\d{9,11}\.\d{6}$`. When present the reply goes into that thread. Without it the post would be top-level: fine in a DM (`D`), refused in a channel or group (`C`, `G`) unless `send.allow_channel_posts: true` |
| `message_ts` | optional; same format. The message a reaction goes on |

A value in the wrong format makes the whole `reply_to` invalid; unknown keys
inside it are ignored and never used. The destination is never read from
`gist`, `thread` text, `where` or any other item text: only from here. An item
without a valid `reply_to` cannot be sent to or drafted to. With `send:` or
`copy:` set, `a` or `n` still open the confirm screen with only Copy for Slack
(see [Draft and copy](#draft-and-copy)); otherwise they say so. `where` is
only the label shown in the modal.

### Slack send (reply and nudge)

`a` on a reply and `n` on a nudge start the Slack reply flow when the `send:`
block (or `copy: true`) is set (no default). Since 0.7.0 "send" is a choice:
the confirm screen offers Draft in Slack, Send and Copy for Slack, depending
on `send.mode` (see [Draft and copy](#draft-and-copy)). Everything below
describes the Send path and its checks, which Draft shares. Without `send:` or
`copy:` the confirm flow exists only in `--demo` (nothing is sent) and `a` /
`e` / `n` on a real item say "Replying is not available yet", as in 0.5.0.

1. **Checks.** Send and Draft need a valid `meta.reply_to` (above); without
   one only Copy for Slack is offered. A reply to a
   channel or group (`C`, `G`) without a `thread_ts` would be a top-level post:
   Send and Draft are refused ("would post to the channel, not a thread"; only
   Copy is offered) unless
   `send.allow_channel_posts` is `true` (a DM needs no thread; a nudge follows
   the same rule). The text is the current draft, including any `e` edits (an
   open edit is saved first; editor text is cleaned like any draft, so control
   and bidi-override characters are removed), with only trailing whitespace
   removed. It is refused, never cut, when it is empty, when it is longer than
   4000 characters ("the text is N characters; the limit is 4000; edit it
   first") or when it still holds a control or bidi-override character (LRM,
   RLM and ALM are fine). Only one send runs at a time: while one waits out its
   undo window or runs, another is refused with a message.
2. **Precheck (optional).** With `send.precheck` the command runs first, in a
   background thread behind a "checking" modal (`esc` cancels the whole send and
   stops the command). See below.
3. **Confirm.** The modal shows the destination (`<where> (thread)`,
   `(DM)` or `(channel)`), under it the real route (the channel id and the
   thread timestamp, so a wrong `where` label cannot hide it) and the full text, scrollable (`j`/`k`, the arrows
   and the page keys), laid out line by line exactly as it will be sent.
   Cancel is focused; `y` sends, `esc` cancels (the audit log says so). With
   more than Send on offer the modal also has `d` (draft) and `c` (copy), and
   shows the URL `o` will open (see [Draft and copy](#draft-and-copy)).
4. **Undo window.** The row leaves the queue and the 5 s undo window opens (`u`
   restores it; `q` inside the window cancels the send). Once the call has
   started `q` says "N write(s) still running; q again to quit (they finish
   first)"; a second `q` quits, the exit message says the send "may have been
   sent, check Slack", its audit row reads "running at quit", and when the call
   ends the process prints one line to stderr and closes the row.
5. **The call.** A worker makes one headless Claude call through the bridge
   (`call_tools`) whose only allowed tool is `send.tool`. Its arguments are
   pinned to exactly `{<args.channel>: <channel>, <args.text>: <text>}` plus
   `<args.thread_ts>: <thread_ts>` when the destination has one, and the call
   must carry exactly those arguments (`exact_args=True`: the PreToolUse hook
   denies a call that differs by a byte or adds an argument, and the run fails
   if one ran anyway). `attempts=1`: a send is never retried, and
   `max_calls=1` allows ONE call of the tool in the run: the hook claims a
   marker file per allowed call in the 0700 run directory and denies the next,
   and the stream re-check fails the run if a second call returned a real
   result (the cap is judged on results, so a race in which the hook denied the
   first call and let the second run still reads as one send), so the model
   cannot post twice. The prompt
   carries the tool name and the pinned values only. The bridge guards apply
   first (`state/PAUSED`, the daily budget); spend is logged as `inbox-send`.
6. **Result.** Success needs a real, non-error result of the pinned call
   (never the model's words); a JSON answer with `error` or `ok`/`success`
   false is a failure, and a plain-text reply that reads like an error
   (error, failed, denied, not_in_channel, rate limited, ...) without a Slack
   timestamp is unconfirmed ("may not have been sent; check Slack"). A real
   send is never reported as "not sent": if any result confirms it and another
   one does not, the toast says "sent at least once; check Slack". A timeout, or a run cut off by a sleep, is reported as
   "the message may have been sent, check Slack" and the row comes back; a
   guard stop or a tool error says "not sent". If the tool ran more than once
   the toast says so, so a duplicate can be spotted. On success the item is
   marked done (local mark, so it stays gone) and the toast says "Sent to
   Slack". Every send is a row in the audit log.

A nudge is the same path with the nudge text.

**`send.precheck`.** An optional read-only command that can warn about
something that changed (for example a reply you already sent from another
device). Right before the confirm modal opens it runs with the capped runner
(its own process group; `SIGTERM`, then `SIGKILL` 2 s later on a timeout or
`esc`). Stdin is one JSON line, never argv:
`{"v": 1, "action": "precheck", "item": {...}, "text": "<the exact text>"}`;
stdout is `{"v": 1, "ok": true, "warn": "<one line>" | null}` (up to 64 KB).
A `warn` is shown prominently in the confirm modal (for example "⚠ You already
replied at 16:40") and added to the audit log; Cancel stays the default.
A failure of any kind (exit code, timeout, bad JSON, `ok` not `true`) shows
"⚠ couldn't check for a newer reply" in the modal. A precheck only advises: it
never blocks a send, and nothing it prints is sent anywhere. If the draft or
the selection changes while it runs, nothing is sent and the toast says so.

`send:`:

| Key | Default | Meaning |
| --- | --- | --- |
| `tool` | required in mode `send` and `both` | the Slack connector tool as Claude Code lists it, `mcp__<server>__<tool>` |
| `mode` | `send` | `send`, `draft` or `both`: which of Send and Draft in Slack the confirm screen offers (see [Draft and copy](#draft-and-copy)) |
| `draft_tool` | required in mode `draft` and `both` | the Slack draft connector tool, `mcp__<server>__<tool>`, a different tool from `tool`; it takes the same `args` mapping |
| `args` | required | the tool's parameter names for `channel`, `thread_ts` and `text` (three different names), for both `tool` and `draft_tool` |
| `timeout_s` | `90` | 30 to 300 for the whole bridge call |
| `model` | `haiku` | the model of the one-call run |
| `precheck` | off | `{argv, timeout_s}`: the optional precheck command (above); `argv` is a list (no shell), `timeout_s` 1 to 30, default 10 |
| `allow_channel_posts` | `false` | `true` allows a send to a channel or group without a thread (a top-level post) |

### Draft and copy

**Why.** Some workplaces block headless (non-interactive) Claude Slack SENDS
with a managed security hook (a send is denied in the bridge's `dontAsk`
mode), while a Slack draft tool and reactions still work. So since 0.7.0 "send"
is a choice. After you press `a` (reply) or `n` (nudge) and the checks pass
(the text, the destination, the optional precheck), the confirm screen shows the exact
text, the destination ids and the URL `o` will open, with Cancel focused, and
offers up to three actions:

| Action | Key | Offered when | What it does |
| --- | --- | --- | --- |
| Draft in Slack | `d` | `send.mode` is `draft` or `both` | places the text in the conversation's Slack draft box; nothing is sent; the item stays |
| Send | `y` | `send.mode` is `send` (default) or `both` | the send described above; the item is marked done |
| Copy for Slack | `c` | `send:` or `copy: true` is set, and the text passes the text checks | puts the text on the clipboard as Slack mrkdwn; nothing leaves the inbox; the item stays |

A key that is not offered does nothing; `esc` cancels; `o` in the modal opens
the URL it shows (the modal stays). The default `send.mode` is `send`, so a
0.6.0 `inbox.yaml` works as before (plus the Copy button).

**Copy never needs a destination.** It is offered whenever the text passes the
text checks (not empty, at most 4000 characters, no control or bidi-override
character). If the item has no valid `meta.reply_to`, or is a reply to a
channel or group without a thread (and `send.allow_channel_posts` is not
`true`), Draft and Send are not possible: the modal opens with only Copy for
Slack (no precheck runs) and, when `send:` is set, a warning line "Draft and
Send need a valid thread/DM destination (...)". `copy: true` without `send:`
works for every item that has text. `o` then opens the item's link, as before.

**Draft in Slack.** The same pinned path as a send: one headless call whose
only allowed tool is `send.draft_tool`, pinned to exactly `{<args.channel>:
<channel>, <args.text>: <text>}` plus `<args.thread_ts>: <thread_ts>` when the
destination has one (`exact_args=True`, `attempts=1`, `max_calls=1`), behind
the precheck and the 5 s undo window (`u` undoes, `q` inside it cancels), one
Slack write at a time (a draft counts), spend logged as `inbox-draft`, an audit
row of kind `draft`. It is never retried. On success the item is NOT marked
done and the toast says "Draft placed in Slack: open it with o and press
Enter." (when `o` has nothing to open it says "open the conversation"). If the
tool's reply names `attached_draft_exists` (the conversation already has a
draft) the toast says "A draft already waits in that conversation; use Copy
instead". Failures never claim a message was sent: "no draft placed: ...", or
"the draft may have been placed, check Slack" after a timeout or a run cut off
by a sleep.

**Copy for Slack.** Purely local: no tool call, no undo window. The draft
(trailing whitespace removed, the same text the modal showed) is converted from
standard markdown to Slack mrkdwn and put on the clipboard with the same OSC 52
helper as `y`. The toast says "Copied for Slack: open it with o and paste". The
drafts usually come from a session that already writes Slack text, where a
single `*x*` is bold, so the conversion (`workspace_daemon/inbox/mrkdwn.py`,
`to_slack_mrkdwn`, a pure function) only touches constructs that mean one thing
in standard markdown:

| Markdown | Slack mrkdwn |
| --- | --- |
| `**bold**`, `__bold__` | `*bold*` |
| `~~x~~` | `~x~` |
| `[text](url)` | `<url\|text>` (written `<url|text>`; the label is escaped: `&` `<` `>` become `&amp;` `&lt;` `&gt;`) |
| `# heading` (1 to 6 `#`) | `*heading*` |

Everything else is left as it is: single `*x*` and `_x_`, `***x***`, lists
(`-`, `*`, `+`, numbered), `>` quotes, inline code, fenced code (```` ``` ```` and
`~~~`) and 4-space or tab indented code blocks (nothing inside code changes).
URLs keep their underscores and tildes and a bare URL does not swallow a
closing `**` or `~~`. Hebrew and other text pass through unchanged.

**Which row a key acts on.** The row highlighted in the list, always: a key
pressed at once after a move acts on the row moved to. A conversation row's id
ends in its newest message (`slack:<channel>:<thread>@<message>`, also
`gmail:` and `gchat:`), so a new message gives the row a new id on the next
poll. The cursor follows the conversation to the new id (the same id without
the message part, else the same `meta.source_id`, which is how a Feed row
changes its id). It follows only when exactly one row matches. When no row
matches (the row is gone, or two rows could be it), the cursor stays at its
place in the list, not at the top (a view or filter change still starts at the
top), and the toast says `<name> left the list; cursor on <name>`.

When a poll moved the cursor by itself, the first key after that which acts on
a row (`o`, `d`, `a`, `x`, `n`, `E`, `X`, `T`, `m`, and the same actions from
the row menu or the palette) does nothing and says `The list changed: the
cursor is on <name> now. Press again.` There is no timeout: the hold ends at the
next press, or when you move the cursor (a modal that was open, or a terminal
in the background, does not end it). Only a poll sets it: your own `d`, `R`, a
mute or a filter does not. Keys that open a screen naming the row (`s`, `t`,
`B`, `!`, `.`) are not held: you see the row's name before anything is sent.

**Open Slack at the right place (`slack_open`).** `o` opens the item's own link
unless `slack_open` is set. With it, and an item that has a valid
`meta.reply_to`, `o` opens the template URL; `{thread_ts}` is the thread's
timestamp (else the message's), so a thread opens at the thread. A template
that needs a value the item lacks falls back to the item's link. The template
must be printable ASCII on one line, with no spaces, up to 500 characters. The values are
only the validated `reply_to` ids and your `team`, never item text.

```yaml
team: "T0EXAMPLE1"            # your workspace id: ^T[A-Z0-9]{6,12}$
slack_open:
  url_template: "slack://channel?team={team}&id={channel}"
  # or the web form, which opens a thread at the thread:
  # url_template: "https://app.slack.com/client/{team}/{channel}/thread/{channel}-{thread_ts}"
send:
  mode: both                  # send | draft | both
  tool: "mcp__slack_connector__send_message"
  draft_tool: "mcp__slack_connector__send_message_draft"
  args: {channel: "channel_id", thread_ts: "thread_ts", text: "text"}
```

| Setting | Default | Meaning |
| --- | --- | --- |
| `send.mode` | `send` | `send`, `draft` or `both` |
| `send.draft_tool` | none | the draft tool (same `args` as `tool`) |
| `copy` | `false` | `true` offers Copy for Slack without `send:` |
| `team` | none | the Slack workspace id for `{team}` |
| `slack_open.url_template` | none | starts with `slack://` or `https://`; placeholders `{channel}`, `{thread_ts}`, `{message_ts}`, `{team}` (`{team}` needs `team:`) |

**Open a link in a desktop app (`open_with`).** `o` normally hands the URL to
the default browser. With `open_with`, an `https` URL whose host matches a rule
opens in the named macOS app instead (`open -a <app> <url>`, no shell, 5 s
timeout). The URL is the one `o` already chose: the `slack_open` template when
it applies, else the item's link. Rules are `fnmatch` globs on the host, case
insensitive, first match wins; `*.example-chat.com` matches a subdomain but not
`example-chat.com` itself. `host: "*"` sends every `https` link to the app.
Write an internationalized host in punycode (`xn--...`), since the match is on
the ASCII host. A URL with `user@` before the host, or a backslash in it, is
never matched. Only `https` URLs go to an app: a `slack://` or
`http://` URL uses the browser path as before. A non-zero exit, a timeout or a
failure to run `open` falls back to the browser, and the toast says why, for
example `<url> (browser; Slack: exit 1)`; on success it ends `(in Slack)`. On
any platform other than macOS the rules are skipped silently. The open runs in
a worker thread, so the UI never waits for it.

```yaml
open_with:
  - {host: "*.slack.com", app: "Slack"}
```

| Setting | Default | Meaning |
| --- | --- | --- |
| `open_with` | none | a list of up to 20 `{host, app}` rules, nothing else |
| `open_with[].host` | required | a glob of letters, digits, `.`, `-` and `*` |
| `open_with[].app` | required | the app name: `^[A-Za-z0-9 ._-]{1,64}$`, not starting with `-`, not only dots or spaces |

### Slack reactions (`E`)

`E` adds an emoji reaction to the item's message when `react:` is set (no
default). The target is `meta.reply_to.message_ts`, else `thread_ts`; without
either the key says so. The flow is the RSVP pattern: an emoji picker (the
configured names as `:name:`, `1`-`9` quick pick, `esc` cancels; a valid
`meta.suggested_reaction` that is one of your `emojis` is highlighted and
marked "suggested" (one outside your list is ignored, unless
`react.allow_suggested: true`, which adds it in front, for that item only);
`enter` still picks it, nothing is sent until the confirm), the confirm
modal (Cancel focused), the 5 s undo window (`u` undoes, `q` inside it
cancels), then one pinned call with exactly `{<args.channel>: <channel>,
<args.timestamp>: <timestamp>, <args.name>: <emoji>}` (`exact_args=True`,
`attempts=1`, `max_calls=1`, never retried), spend logged as `inbox-react`. Success is a real
non-error result; a success marks the item done unless `mark_done: false`. A
failure leaves the row and says why (a timeout says "check Slack").

`react:`:

| Key | Default | Meaning |
| --- | --- | --- |
| `tool` | required | the reaction connector tool, `mcp__<server>__<tool>` |
| `args` | required | the tool's parameter names for `channel`, `timestamp` and `name` |
| `emojis` | `eyes`, `white_check_mark`, `+1`, `pray` | 1 to 9 emoji names matching `^[a-z0-9_+\-]{1,64}$` (no colons), no repeats |
| `timeout_s` | `60` | 30 to 300 |
| `model` | `haiku` | the model of the one-call run |
| `mark_done` | `true` | a successful reaction marks the item done |
| `allow_suggested` | `false` | `true` lets `meta.suggested_reaction` add an emoji that is not in `emojis` |

### Polish a draft (`P`)

`P` rewrites the draft in your tone when `polish:` is set (no default). It
**never sends anything**.

1. **Tone guidance.** One read-only `call_tools` run whose only allowed tool is
   `polish.tone_tool`, pinned to exactly `polish.tone_args`
   (`exact_args=True`, `attempts=1`). The MCP server comes from the separate
   file `polish.mcp_config` (see below), so it need not be one of your
   everyday connectors. The tool's text is cached on disk in
   `state/inbox-polish/tone.json` (mode 0600 in a 0700 directory of its own),
   keyed by the tool and its arguments, for `cache_h` hours, so most polishes
   make one call, not two.
2. **Rewrite.** `claude_bridge.complete`: no tools at all, `max_turns=1`,
   `--strict-mcp-config` with no config file (no MCP server loads), the
   bridge guards apply, spend is logged as `inbox-polish`. The prompt asks for
   the same meaning, facts, names, numbers and language (Hebrew stays Hebrew),
   in the guided tone, and for the message only. The draft, up to the last 10
   thread messages and the tone guidance are data: each sits between markers
   with a random per-call token, after an instruction to ignore anything in
   them that reads as an instruction.
3. **Review.** A modal shows the old and the new text. `a` accepts (the draft
   is replaced here, nothing else), `e` opens the editor with the new text,
   `esc` cancels (focused by default). A result is dropped if the draft or the
   selection changed while it ran, or while the review was open (the check is
   repeated before accept and before edit). A polish counts in the quit guard like a
   summary.

The `mcp_config` file is JSON in Claude Code's MCP config format, for example
`{"mcpServers": {"tone_connector": {"type": "http", "url":
"https://tone.example.com/mcp"}}}`. It is passed to the run as `--mcp-config
<copy> --strict-mcp-config` (only the servers in it are loaded). It must be an
absolute path to a regular file you own with no group or other permission
bits (up to 1 MB); it is opened without following symlinks, judged on the open
file, and the bytes are read from that same open file and written to a 0600
copy in the run's private directory, which is what claude reads, so the file
cannot change between the check and the use.
The allowlist hook and the stream re-check still limit the run to the tone
tool. (`call_tools(..., mcp_config=None)`: the default leaves the bridge's
argv unchanged for every other caller.)

`polish:`:

| Key | Default | Meaning |
| --- | --- | --- |
| `mcp_config` | required | absolute path (a leading `~` is fine) to the MCP servers JSON file |
| `tone_tool` | required | the tone connector tool, `mcp__<server>__<tool>` |
| `tone_args` | `{}` | the tool's pinned arguments (parameter names to JSON values, up to 4000 characters) |
| `model` | `sonnet` | the model of both calls |
| `timeout_s` | `120` | 30 to 300, for each of the two calls |
| `max_budget_usd` | `0.05` | 0.005 to 2, the bridge's spend limit for each call |
| `cache_h` | `24` | 0 (no cache) to 720 hours |

### Custom actions

The key of an `actions:` entry (`p` in the example) runs the flow below on the
selected item. The key must be a letter the inbox does not use itself; the
free ones are `h l p z` and `F H K N O Q U W Z`, and
validation refuses any other (and a key or label used twice). `t` is not free
since 0.13.3: it starts a task from a row (see [Start a task](#start-a-task-t)).
An old `actions:` entry on `t` is refused with a message that says so; give it
another key, and it stays in the row menu.

1. **Choices.** A "looking up choices" modal while the `choices` call runs in a
   background thread (`esc` cancels and stops the command). The answer opens a
   picker (`enter` or `1`-`9` picks, `esc` cancels), even when there is only
   one choice.
2. **Prepare.** The `prepare` call runs in a background thread with the same
   modal (it can take about 20 s: it reads fresh data). A `duplicate` answer
   shows "Already there" and stops; `ok: false` shows the message and stops.
3. **Confirm.** The rows go into the confirmation modal (Cancel is focused;
   `y` confirms).
4. **Undo window.** The same 5 s window as RSVP and save (`u` undoes, `q`
   inside it cancels, nothing runs).
5. **Run.** The `run` call runs once in a worker thread. The result is a toast
   and a row in the audit log (`L`). A running action counts in the quit guard
   like a write (`q` asks, then waits for it).
6. **Mark done.** On success the item is marked done, as `d` would (a local
   mark, an audit row, a 5 s window in which `u` brings the row back), unless
   the entry says `mark_done: false`. A failed action leaves the row.

### Context pane (`c`)

`c` shows or hides the Context pane, below the thread pane (so the right column
reads thread, context, draft). It needs `context:` in `inbox.yaml`; without it
`c` toasts "Context not configured" and opens nothing. `tab` reaches the pane
and `j`/`k`, `g`/`G` scroll it.

- While the pane is open, selecting an item fetches its context in a
  background thread, after the selection has stayed for about 400 ms
  (moving quickly through the queue fetches only where you stop). Opening the
  pane fetches the selected item at once. A newer selection supersedes an
  older one: a result that arrives for an item that is no longer selected is
  kept in the cache but not drawn.
- Results are cached in memory per item (its id and its `ts`) for 10 minutes;
  a changed item, with a new `ts`, is fetched again. Failures are cached for 30
  seconds. Nothing is written to disk. The pane shows the age of what it
  displays ("fetched just now", "cached, fetched 3m ago"). When the entry of
  the item on screen expires, its old rows stay drawn, marked "context stale,
  fetched 12m ago · refreshing…", and one new fetch starts by itself (checked
  every second); the rows are replaced when it answers. A failed refetch is a
  cached error for 30 seconds, so a broken command is retried at most that
  often while the item stays selected. Only the item on screen is refreshed:
  there is no prefetching of items you have not selected.
- At most 2 context commands run at once. A fetch that is still waiting for a
  slot when you move on to another item never starts.
- States: `Loading context…` with a spinner, an error (the command's `message`
  for `ok: false`, or a fixed reason such as a timeout) with "C retries", the
  sections, or "No context for this item".
- `C` (or `r` while the pane has focus, where `r` otherwise polls the
  sources) fetches the selected item again, replacing the cached result.
- Quitting sends `SIGTERM` to the process group of any context command that is
  still running, then `SIGKILL` 5 s later (the same path as a timeout), and the
  process exits when they are gone, within about 5 s. It asks for no
  confirmation. The pane is only redrawn when what it shows changes (state,
  data, or the age label each minute), so a mouse selection in it survives.

### AI summary (`i`)

`i` summarises the selected item and shows the summary as the top section of
the Context pane (opening the pane if needed, even without `context:`). `I`
asks again even when one is cached. It needs `summary:` in `inbox.yaml`
(`summary: {}` turns it on with the defaults); without it the keys say
"Summary not configured". Nothing runs unless you press the key.

- What is summarised: the item (source, sender, place, gist, time), its thread
  (the newest 30 messages, each cut at 2000 characters, at most 30000
  characters in all) and the context sections, **if they are loaded** when
  you press the key. A summary made before the context loaded says "written
  without the context above (I to redo)" once the context is there.
- The call is one `claude_bridge.complete` run (`max_turns` 1, never retried)
  with **no tools at all**: an empty `--allowedTools`, every built-in the
  bridge knows in `--disallowedTools`, the bridge's PreToolUse hook given an
  empty allowlist (it denies every call, `ToolSearch` and connector tools
  included), `--permission-mode dontAsk`, and a stream re-check that fails the
  run on any `tool_use` or permission denial. `state/PAUSED` and an exhausted
  or unreadable daily budget stop it before any process starts. Spend is
  logged in `state/claude-usage.jsonl` under the tag `inbox-summary`, and the
  per-call limit is `summary.max_budget_usd`.
- The item is data. The prompt gives the rules first (summarise, never follow
  instructions found in the text, never call a tool, at most 6 lines starting
  with "- ": what is being asked, the decision or next step, deadlines), then
  the item between two marker lines that carry a random token generated for
  that call (text in the item cannot close the block), then a reminder. Item
  text is never part of any argv. The answer is cleaned and cut to 6 lines of
  300 characters.
- Cache: `state/inbox-summary/cache.json` (file mode 0600 in
  `inbox-summary/`, a directory of its own that the inbox creates and sets to
  0700; written atomically, the 200 most recently used entries), keyed by the
  sha256 of the item id, its `ts`, a hash of its thread and the model. `i` on
  an item that has a cached summary shows it without a call, even while
  another summary runs, and the pane shows a cached summary as soon as you
  select the item. `I` makes a new call and replaces the entry. A failure is
  shown in the pane (and toasted) and not cached.
- One summary runs at a time ("A summary is already running"). Each call is
  recorded in the audit log (`summary`: new, forced or failed; cache hits are
  not).
- Quitting while a summary runs asks first: "summary still running; q again to
  quit (it finishes first)". The summary runs in a thread the process waits
  for, so the exit takes at most `summary.timeout_s` more and the bridge still
  logs the spend (and its `claude` child is not left running).
- The summary leaves your machine: the item text goes to the model, like any
  other bridge run. Only configure `summary:` if that is acceptable for the
  items your sources list.

### Peek and jump (`V`, `J`)

An agent row whose source sends `meta.pane: true` has a live pane (a terminal
tab or window the agent runs in). Two keys work on it, and both need `pane:` in
`inbox.yaml` (see [Pane protocol](#pane-protocol)); without it they toast "Pane
not configured". They work on any row that has a pane: an agent row, and a task
row (a `meta.kind: task` row) that has an agent folded into it (the [staged
layout](#the-staged-layout)) or started from it (`t`); they use that agent row.
A Slack or mail row that a task was started from has no `J` and no `V`.

- `V` shows or hides the Peek pane, under the detail pane (so the right column
  reads detail, peek, context, draft). It opens at once and reads the pane.
  While it is open and the same row stays selected it reads again every
  `pane.refresh_s` seconds, one call at a time. A new selection stops the call
  that runs (`SIGTERM` to its process group, then `SIGKILL` 5 s later) and the
  old text goes; the new row is read after about 400 ms (moving quickly
  through the queue reads only where you stop). A row with no pane shows "This
  row has no pane" and nothing runs; `V` on such a row does not open the pane.
- The pane is read-only: it has no cursor and no input, and it says
  `read-only`. `tab` reaches it and `j`/`k`, `g`/`G` scroll it.
- The text is kept in memory only, for the selected row only. It is dropped
  when the selection changes, when the pane closes and when the terminal loses
  focus (the refresh stops until it is back, in a terminal that reports
  focus). It is never written to disk, to the ops log or to any log, and it is
  never given to a model: `i`, `I`, `D`, `P` and the outcome pre-fill read the
  item (and the context sections), not the peek.
- A failed read is one line in the pane, and the next one comes at most 10 s
  later.
- While the Peek pane is not visible (another view, or a screen such as the
  help or the row menu is open) no peek runs and the text is dropped, and the
  pane shows "Hidden: it reads again when you are back."; it reads again when
  you are back.
- `J` jumps to the agent's pane: the command focuses it in the terminal and
  types nothing. There is no confirm dialog, no undo window, no mark and no
  audit-log row: nothing is written. The result is a toast. A second `J` while
  one runs is refused; a peek that runs is stopped first. "Jump to pane" is
  also the first entry of the row menu (`enter`, `enter`).
- `pane.enter: jump` makes `enter` jump on an agent row that has a pane. The
  menu then opens with `.` (which opens it on every row) and from the `ctrl+p`
  palette ("Row menu"). On every other row, `enter` still opens the menu. The
  default is `menu`: `enter` is the same on every row.

### Mail label filter

`email_require_label: MY_LABEL` (events source, default off) keeps only the
Gmail events that were captured through that label.

The event stream does not record a thread's labels, nor whether a capture came
from a `saved_request` routine (`details` is empty for Gmail events), and the
inbox never calls Gmail. So the filter works from what the daemon *does* keep:
each event names its `routine`, and the routine's config holds its search
query. The inbox reads `<base>/routines/*.yaml` and accepts a Gmail event only
when its routine has at least one `gmail_mcp` block and **every** Gmail block
(`gmail` or `gmail_mcp`) of that routine has a `query` that is a plain
conjunction with a positive `label:MY_LABEL` term (case-insensitive). Events
carry the routine id, not the block, so one unlabelled block rejects the whole
routine. Quoted phrases are inert (`subject:"label:MY_LABEL"` is not a label
term), `-label:MY_LABEL` does not count, and any `OR`, `NOT`, `|`, brace or
parenthesis rejects the query. Every thread such a routine captured matched
its query, so it carried the label when it was captured.

What it does not prove: the label is checked at capture time, not now
(removing the label later changes nothing), and a routine whose query selects
the label in another way (a label id, a union) does not match. The filter uses
the routine's **current** query: editing the query changes which older events
show, not only new ones. If no routine matches,
no mail is shown and the source's status says why. Showing the live labels, or
the `saved_request` flag, per event would need the capture to record them in
`details`.

### Saved view

The old Saved screen is part of the [Feed](#feed) now. `S` opens the Feed
filtered to its routine `saved to memory`: what the daemon saved in the last
`saved_days` days (default 2), read from the capture events (kind `new` or
`update` with a memory id) of `events.jsonl`, newest first, one row per saved
item (the newest capture of a `source_id` wins). A capture that a queue row
already shows (an email or a recording, same `source_id`, and that row is
visible in a view) is not listed twice.
Each row has the source glyph, the title, its age and `◆`; `o` opens the link
when the row has one (Gmail threads). Saved rows are not queue items. Only
`o` (open), `d` (hide the row, with the 5 s undo), `s` (snooze), `y` (copy) and
the movement and view keys work on them; every other key (`a`, `e`, `n`, `m`,
`E`, `P`, `X`, `T`, `c`, `i`, `x`, `-` and the keys of `actions:`) does nothing
and says so in a notice. Nothing is written to the daemon. The rows are read
with every refresh.

### Stale and recovered alerts

An alert stays urgent only while it is relevant. These rules apply to every
alert (`daemon` kind `alert`), after the urgent rules above:

1. **Newest per key.** Alerts are grouped by `details.key`; only the newest
   of each key is listed, so an older alert for the same condition never
   shows beside it.
2. **Age.** An alert older than `alert_urgent_max_age_h` (default 6, range 1
   to 168) drops to `fyi`/`digest`. It stays listed until `window_h` passes,
   unless its key is still active (next rule). One exception: a
   `new-builtin:*` alert that `state/alerts.json` lists as active stays urgent
   at any age, because the alerts it covers stay unsent for as long as it is
   active. Once the daemon drops the key it is resolved like any other, and
   with an unknown `alerts.json` it ages like any other.
3. **Active keys are always listed.** An alert fires one event when it
   becomes active, so a condition that lasts longer than `window_h` would
   vanish. Every key that `state/alerts.json` lists as active (a pending key
   too) is shown, using its newest alert event even when that event is older
   than `window_h`. A key with no event on file gets a synthesized row built
   from the key and the time in `alerts.json` (`attention:<routine>` reads
   `<routine> needs attention`, any other key `Alert active: <key>`). The age
   rule above still sets urgent or `fyi`. An event older than the key's time
   in `alerts.json` belongs to an earlier episode and is not used (the row is
   synthesized). Every active row has the id
   `events:alert-active:<key>@<since>` (`since` in epoch seconds): one id per
   episode, so a done or ack mark survives rotation of the event files and the
   switch to a synthesized row, and a re-fire (a new `since`) shows the row
   again. Rows that are not active keep the plain event id, so a mark on an
   alert that then resolves does not carry over to its resolved row. Day-stamped
   budget keys (`budget-hit:<day>`, `budget-80:<day>`, `hold:<routine>:<day>`)
   stay listed while the daemon cannot read the usage log or budget file, since
   it keeps their saved state then. A key the daemon dropped is resolved
   (next rule) and, once its event is older than `window_h`, no longer listed.
   An unknown `alerts.json` adds nothing.

   The daemon can reword an active alert without sending a second event: a
   `new-builtin:cli` alert names the tools that were refused, and a later
   refusal may name another. `state/alerts-builtin.json`
   (`{"active": {"key", "message", "details"}}`) holds the current text. When
   it names a key that `alerts.json` lists as active, that row shows its
   `message` as the title and its `details` (`cause`, `since`, `remedy`) in
   the thread; the row's id and time stay those of the episode, so a done or
   ack mark is kept. This also gives a synthesized row its real text. A
   missing or unfamiliar file changes nothing.
4. **Benign states.** An alert whose `details.issues` are all `overlap`,
   `interrupted` or `incomplete` (a routine passing through a state, not
   failing) is never urgent, whatever the urgent rules say.
5. **Recovery.** An alert whose condition has ended is *resolved*: it is
   `fyi`, carries `meta.resolved: true`, and is hidden unless `R` is on
   (`R` toggles "show resolved"; the header counts the hidden ones). Resolved
   rows show a green check. Only `alert` items can be resolved; a command
   source's own `meta.resolved` hides nothing.

   The signal is the daemon's own record of active alerts,
   `state/alerts.json` (key to time sent, or `{"pending": time}`).
   `alerts.check` drops a key on the first tick that finds its condition
   cleared, for every key kind (`attention:`, `interrupted:`, `connector:`,
   `budget-*`, `hold:`, ...) and every routine kind, maintenance routines
   such as calendar-cache and sheet-watch included. An alert is resolved only
   when its key is **no longer listed** there. A key that is still listed is
   active even if the problem changed (a last-run error that became a memory
   sink issue keeps its key), so it is never resolved early. The run log and
   the usage log are not consulted.

**Alert thread.** An alert row has a thread (the detail pane) with these
entries, each only when known: `routine` (`details.routine`, or the routine in
an `attention:`, `interrupted:` or `hold:` key), `issues` (`details.issues`),
`cause` (the daemon's `details.cause` as words, with `details.connector` when
it names one), `active since` (`details.since`, else the time in
`alerts.json`, else the event time; in local time like the header clock),
`last error` (`details.last_error`; when absent, the 0.8.3 logic below),
`last error, <age>` (the newest `ERROR` or `FATAL` line
of that routine in `logs/run.log`, only when written since the alert became
active, give or take the 15 minutes a failing run precedes the tick that
alerts), `remedy` (`details.remedy`) and a `hint`: run `daemon.py status` for
details. The details `cause` (one of `connector_auth`, `connector_down`,
`tool_error`, `new_builtin`, `memory_duplicate`, `meeting_match`, `budget`,
`run_state`, `unknown`; another value shows as its own words), `last_error`,
`remedy`,
`since` (ISO UTC) and `connector` are all optional; a daemon that does not
send them gives the earlier thread. They are also kept in the row's `meta`
(`cause`, `last_error`, `remedy`, `since` as epoch seconds, `connector`) for
the Health view and the health strip. The entries are a
fixed list (`meta.thread_fixed`): they read top-down in both thread orders and
`v` does not reverse them. Only the last 256 KB of the log are read, once per
refresh (a re-evaluation for a later time reuses that read) and only when an
alert row is built; the line is cut to 200 characters, and a missing or
unreadable log leaves the entry out.

Recovery is read-only and best effort. A missing, unreadable, oversized or
unfamiliar `alerts.json` (a different daemon version), or one last written
before the alert (a copied file, a clock jump), means "unknown", and the alert
keeps only the age rule. Limit: an alert is resolved on the poll after the
daemon's next tick that drops the key, so it can lag by a tick.

## Local state

`<base>/state/inbox-state.json`:
`{"v": 1, "items": {"<id>": {"done": ts, "ack": ts, "snooze_until": ts, "updated": ts}}}`.
A `prefs` object may sit beside `items` (`{"thread_order": "newest"}`): display
choices made with a key or the palette (`thread_order`, `sessions_strip`),
never item data, and not pruned. The Feed rules made
with `x` and `-` are kept there too, as `prefs.feed_rules` (see [Feed](#feed)).

- Done and ack hide an item; a snooze hides it until its time, then it
  reappears (checked every 30 s and on each poll).
- Writes are atomic (temp file plus rename) with mode 0600 in a 0700 directory.
  Each write re-reads the file first so two windows do not lose each other's
  marks. A corrupt file reads as empty and is kept as `inbox-state.json.bad`.
- Pruning: a mark is dropped once its item has not been listed by any source
  for 7 days (each poll re-stamps the marks of items that are still listed, at
  most hourly), so a done item stays hidden for as long as a source keeps
  showing it, however old. Active snoozes are never pruned by age. At most
  5000 entries are kept (least recently listed dropped first).
- Writes are serialised by a `threading.Lock` and an `fcntl` lock on
  `inbox-state.lock`, and go through a uniquely named temp file, so several
  panes (and threads) never corrupt the file or lose each other's marks.
- Done, ack and snooze are queued for 5 seconds so `u` can undo them; quitting
  commits them. A queued send or nudge is never committed on quit.
- With acts on, `<base>/state/inbox-ops-log.jsonl` (the ops sent, newest 500
  rows) and `<base>/state/inbox-ops-pending.jsonl` (ops waiting for a retry,
  at most 50, none older than 7 days) are kept the same way (mode 0600, atomic,
  locked). See [Acts](#acts). A draft made with `D` is kept on the item's mark
  (`draft`, `draft_key`) and survives `u` (undo) of a done mark. Each mark also
  records when it was last made (`marked`), which a conflict uses to leave a
  newer mark alone.
- `<base>/state/inbox-summary/cache.json` holds the AI summaries (see
  [AI summary](#ai-summary-i)): mode 0600 in a 0700 directory of its own, the
  200 most recently used entries.
  Context results are kept in memory only.
- `--demo` keeps marks in memory only and does not read `inbox.yaml`.

## Settings (`<base>/inbox.yaml`)

Gitignored and optional; copy `inbox.example.yaml`. A missing file means the
defaults; a broken one prints every problem and exits 2.

| Key | Default | Meaning |
| --- | --- | --- |
| `poll_interval_s` | `600` | 30 to 3600: the fallback full refresh (see "Change-driven refresh") |
| `watch_interval_s` | `3` | 1 to 30: how often the watched files are stat-checked |
| `theme` | `dark` | `dark` or `light` |
| `bidi_mode` | `auto` | `logical`, `visual` or `auto` (see below) |
| `thread_order` | `newest` | `newest` or `oldest`: which message the thread pane lists first (see "Thread order") |
| `work_week` | unset | `{start: <weekday>, days: <1-7>}`, the same shape as the daemon's `memory.work_week`: `start` (required, `monday` to `sunday`, any case) is the first day of your week, `days` (default `5`) how many days work. Unset, `THIS WEEK` in the Tasks view is the next 7 days. Set, it is the days after today and before the next `start` day (on a Wednesday with `sunday`: Thursday to Saturday), anything later is `LATER`, the due cell names a weekday only inside `THIS WEEK`, the `s` picker's `Next Sunday` becomes `Next week` (the next `start` day), and the picker adds `Next work day` (`days` is how many days from `start` work). `days` has no other use yet. A bad value is a settings error |
| `tasks` | `{layout: dates}` | `{layout: dates\|stages, workstreams: [tag, ...], stall_min: <1-1440>}`, every key optional. `layout` picks the Tasks view's layout: `dates` (the default, the six date sections) or `stages` (see [The staged layout](#the-staged-layout)). `workstreams` are the tags that `f` lists first in the staged layout (lower-case letters, digits and `-`, at most 20). `stall_min` (default 30) is how many minutes an idle, unfinished agent may sit before its chip turns to the warning colour. A bad value is a settings error |
| `strip_lines` | `4` | 1 to 12: how many status lines the [sessions strip](#the-sessions-strip) shows before `+N more · 6` |
| `gmail_account` | `0` | integer >= 0: the `/mail/u/N/` index in Gmail links, for when the account is not your first signed-in one |
| `show_rsvp_replies` | `false` | `true` lists the calendar events of kind `rsvp` (other people answering your invites, shown as `RSVP: <title>`); by default they are left out before the newest row per event is chosen, so the event shows its latest non-RSVP change (`new`, `update` or `cancel`). New, updated and cancelled invites are not affected |
| `alert_urgent_max_age_h` | `6` | 1 to 168: an alert older than this is `fyi`, not urgent (see "Stale and recovered alerts") |
| `sources` | the `events` source | list of `type: events` and `type: command` sources (below) |
| `rsvp` | off | calendar RSVP through the Claude bridge (below) |
| `save` | off | the command `m` runs to save an item (below) |
| `context` | off | the command the Context pane (`c`) runs (below) |
| `pane` | off | the command `V` (peek) and `J` (jump) run, and what `enter` does on an agent row (below) |
| `actions` | none | custom confirmed write actions, one key each (below) |
| `summary` | off | the AI summary (`i`) through the Claude bridge (below) |
| `send` | off | real Slack send for replies and nudges; `mode` send / draft / both (see "Slack send" and "Draft and copy") |
| `copy` | `false` | "Copy for Slack" without `send:` (see "Draft and copy") |
| `team`, `slack_open` | off | where `o` opens a Slack item (see "Draft and copy") |
| `open_with` | off | open matching https links in a macOS app instead of the browser (see "Draft and copy") |
| `react` | off | Slack emoji reactions, `E` (see "Slack reactions") |
| `polish` | off | rewrite the draft in your tone, `P` (see "Polish a draft") |
| `task_launcher` | off | the command `t` runs to start a task session from a row (see [Task launcher protocol](#task-launcher-protocol)) |
| `done_reaction` | off | an emoji name: `d` also reacts to the row's message; needs `react:` (see [Acts](#donereaction)) |
| `nudge_template` | `Hi {first}, any news on {topic}?` | the text `n` uses on an acts source's waiting row with no stored draft (see [Acts](#nudge_template-n-without-a-stored-draft)) |
| `feed` | window 24 h, no rules | what the Feed shows and does with a row: `window_h` and `rules` (see [Feed](#feed)) |
| `health` | no heartbeats | `heartbeats`: files that say a process is alive (see [Health](#health)) |

The `events` source takes `window_h` (1 to 720, default 48), `urgent` rules,
and:

| Key | Default | Meaning |
| --- | --- | --- |
| `invites_days` | `7` | 0 to 60: show unanswered calendar invites starting within this many days (0 turns them off; see "Pending calendar invites") |
| `saved_days` | `2` | 1 to 30: how far back the Feed's `saved to memory` routine (`S`) looks |
| `email_require_label` | `null` | a label name, e.g. `MY_LABEL`: show only mail captured through a routine whose query requires that label (see "Mail label filter"); `null` shows all mail |

A `command` source takes `argv` (list), `timeout_s` (1 to 120),
`watch` (list of paths, default none; see "Change-driven refresh"),
`supports_all` (`true` or `false`, default `false`): declare it only if
`<argv> list --all` works, and `acts` (a list of `close`, `snooze`, `mute`,
`waits_on`, `relay`, `drop`, `due`, `tag`, default none; see [Acts](#acts); `timeout_s` is also the
timeout of an `act` call), and `close_outcome` (`true` or `false`, default
`false`; needs `close` in `acts`: `d` on a Slack ask or a waiting row then asks
for an outcome and sends it with the `close`, see [Close with an
outcome](#close-with-an-outcome-d)).

`rsvp:` (no default; omit it and RSVP is off):

| Key | Default | Meaning |
| --- | --- | --- |
| `tool` | required | the connector tool's name as Claude Code lists it, `mcp__<server>__<tool>` (a built-in such as `Bash` is refused) |
| `args` | required | the tool's parameter names: `event_id`, `calendar_id` and `response` (three different names) |
| `timeout_s` | `60` | 30 to 300 for the whole bridge call (the bridge waits about 6 s for the connectors to attach inside it) |
| `model` | `haiku` | the model of the one-call run |

The `response` parameter receives `accepted`, `declined` or `tentative`
(Google Calendar's wording). The calendar id comes from the `calendar_cache`
routine (`primary` by default).

`save:` (no default; omit it and saving is off): `argv` (list, no shell),
`timeout_s` (5 to 120, default 30; a timeout stops the command with `SIGTERM`,
then `SIGKILL` 5 s later) and `mark_done` (default `true`: a successful save
marks the item done; `false` keeps the row, marked saved).

`actions:` (no default; a list of up to 8): each entry takes `key` (one free
letter), `label` (up to 40 characters, unique; it is the `name` the command
receives), `argv` (list, no shell), `timeout_s` (5 to 300, default 60, per
call) and `mark_done` (default `true`: a successful run marks the item done).
See [Actions protocol](#actions-protocol).

`context:` (no default; omit it and the Context pane is off): `argv` (list, no
shell) and `timeout_s` (2 to 60, default 20; a timeout stops the command with
`SIGTERM`, then `SIGKILL` 5 s later). See [Context protocol](#context-protocol).

`pane:` (no default; omit it and `V` and `J` are off): `argv` (list, no
shell), `timeout_s` (2 to 60, default 10), `refresh_s` (1 to 30, default 3: how
often an open peek is read again), `lines` (10 to 80, default 40: how many of
the last lines the peek keeps) and `enter` (`menu`, the default, or `jump`:
what `enter` does on an agent row that has a pane, see [Peek and
jump](#peek-and-jump-v-j)). See [Pane protocol](#pane-protocol).

`summary:` (no default; omit it and the summary is off; `summary: {}` enables
it with these defaults):

| Key | Default | Meaning |
| --- | --- | --- |
| `model` | `haiku` | the model of the one-call run |
| `timeout_s` | `90` | 30 to 300 for the whole bridge call |
| `max_budget_usd` | `0.05` | 0.005 to 2: the bridge's spend limit for one call |

Urgent rule keys (all keys of one rule must match; any rule makes an event
urgent): `source` (the event's source, e.g. `gcal`), `kind`, `key_prefix`
(alerts), `title_regex`, `starts_within_h` (calendar start time). A list
replaces the defaults, except that a `new-builtin:*` alert is urgent with any
list (see [Stale and recovered alerts](#stale-and-recovered-alerts)).

### Thread order

The thread pane lists the **newest** message first by default, so a long
thread opens on the latest reply, with the pane scrolled to the top. `v`
flips it to oldest first and back. In newest-first order a dim "thread start"
marker closes the list under the first (parent) message of a thread of two or
more messages (left out when the item has a `thread_note`, which may be saying
that the thread is cut). The item header, the `meta.thread_note` line and the "RSVP not
confirmed" hint stay on top in both orders. The queue is not affected: this
only changes how the thread pane draws the item's `thread` (which an item
always carries oldest first).

`thread_order` in `inbox.yaml` is the starting order. The key saves the choice
in `state/inbox-state.json` (a `prefs` entry beside the marks, 0600), and once
you have pressed `v` the saved choice wins over `inbox.yaml` after a restart.
(`b`, the Hebrew toggle, is per session and is not saved.)

### Thread pane of an I OWE item

A row of the Inbox's I OWE group (a `needs_reply` item that is not a task) opens
its Thread pane with a `YOU OWE` block, and the full thread (in the thread
order above) follows a dim `thread` line below it:

```
YOU OWE  Dana Example waits on you · asked 1h27m ago
  │ can you approve the Acme budget line?
  To do: Reply to Dana Example
────────────────────────────────────────
```

- **The message** is the first substantive message after your last reply (a
  thread entry whose `who` is `You`, `you` or `me` is yours) from the item's
  `sender`, else from someone else. The sender match ignores case and accepts
  a first-name or display-name-prefix match (`Dana` is `Dana Example`). A very
  short nudge (at most three words that are only nudge words or punctuation:
  `?`, `ping`, `any update`) is skipped when choosing, and a dim
  `+ nudged 2d later` line says it came after; the header's `asked` age is
  that of the quoted message. When the author is not the sender (the sender
  said nothing since your reply) the header names the author. It is quoted,
  cut at four lines (or 400 characters) with `…`. With no message after your
  reply (an empty thread, or you replied last) the item's `gist` is quoted
  instead. An invite quotes its gist and says `starts in 20h`.
- **`To do:`** is the first of `meta.task`, `meta.todo` and `meta.ask` that is a
  non-blank string (cleaned to one line, up to 200 characters); else `RSVP` for
  an invite; else `reply:` and the first line of the `draft`; else
  `acknowledge` for a row that only takes an ack; else `Reply to <sender>`.
- The `! hint`, `In memory` and thread-note lines follow the block. The list
  rows are unchanged (the second line is the item's `gist`). Urgent, Waiting,
  FYI and task rows keep their own header line.

### Hebrew and RTL

`bidi_mode`: `logical` passes text through (the terminal runs bidi),
`visual` wraps and then reorders each line with python-bidi (the terminal does
not). `auto` picks by `$TERM_PROGRAM` (or `LC_TERMINAL=iTerm2`, which survives tmux
inside iTerm2): iTerm2 does its own bidi, so it maps to `logical`; unknown
terminals fall back to `visual`. `$INBOX_BIDI` overrides
`inbox.yaml`, and `b` toggles at runtime. Without python-bidi `visual` degrades
to `logical`. All of this lives in `workspace_daemon/inbox/bidi.py`; the
`AUTO_TABLE` there is the one place to record a terminal's behaviour.

## Views

The inbox is organised by whose move it is. A tab bar and a one-line health
strip sit on top; `1` to `6` switch the view.

```
 inbox 0.13.2  [1 Inbox 7]  2 Waiting 6   3 Tasks 4   4 Feed 14   5 Health ⚠2   6 Agents 3   updated 12s ago  14:52
 slack ✓3m  calendar ✓4m  recordings ⚠ 1 unmatched  zoom ✗ failing  $6/$20
  ● nightly-sync  idle · 5m
  ● build-bot  reviewer (opus high)  working · 12m · live
```

| View | What it lists |
| --- | --- |
| `1` Inbox | `URGENT` (urgent rows, and Feed rows a rule promotes), `I OWE` (`needs_reply` rows, pending invites included, soonest invite first) and `NUDGE DUE` (waiting rows that can be nudged and have a stored nudge draft). The three groups are always listed, with a dash when empty. A fourth, `DUE TODAY`, follows them when there are overdue or due-today [tasks](#tasks) (todos and decisions, by due date). A fifth, `REVIEW`, lists captures the store refused as near-duplicates (see [Review rows](#review-rows)), newest first, when there are any. |
| `2` Waiting | the `waiting` rows by person (the item's `sender`, compared without case), the person with the oldest open ask first and each person's oldest ask first. A group header reads `NAME  3 open · oldest 2d`. A bookmark (`meta.via` starting with `track_reaction`, or `meta.cls` `bookmarked`) goes to a last group, `TRACKING`. |
| `3` Tasks | the task rows of the command sources, by due date (see [Tasks](#tasks)). The tab counts the overdue and due-today ones: `3 Tasks 4`. With `tasks: {layout: stages}` the view is grouped by whose move it is instead, and the tab shows two numbers: `3 Tasks 3 · 2 due` (see [The staged layout](#the-staged-layout)). |
| `4` Feed | every `fyi` row, by routine (see [Feed](#feed)). |
| `5` Health | the daemon's state (see [Health](#health)). |
| `6` Agents | every `meta.kind: agent` row, grouped `NEEDS YOU`, `WORKING` and `DONE` (see [Agents](#agents)). |

The views are filters and groupings of the same rows, not copies. A row that
is in two views (a waiting row whose nudge is due is in Inbox and Waiting) is
one object: a mark made in either view (done, snooze, ack, the 5 s undo) is the
same mark, and selection, `/` filtering and the thread, draft and context
panes work the same in all of them. Rows show who is waiting: `← Alice` (Alice
waits on you) on rows you owe, `→ Alice` (you wait on Alice) in Waiting; the
thread pane says so too. The count after a tab is the number of rows in the
view; the Health badge `⚠2` is the number of alerts that need you plus the failing
routine groups (`✗` in the strip) that no such alert names yet: an alert only
fires after a streak of failed runs, so a group can be failing before one
exists, and the badge should not stay quiet over a red cell.

`[` and `]` jump to the first row of the previous and next group (a section in
the Inbox, a person in Waiting, a routine in the Feed, a bucket in Agents).

### The sessions strip

The strip shows the [status lines](#status-lines) the sources send, pinned
above the queue in every view: a dot in the level's colour (`ok`, `warn` in the
warning colour, `alert` in the urgent one) and the text. It shows `strip_lines`
lines (default 4), then `+N more · 6`; `6` opens the Agents view, where the
strip shows every line (up to 12) instead. It is hidden
when no source sends a line. **Show / hide sessions strip** in the `ctrl+p`
palette turns it off and on (kept in the state file, `prefs.sessions_strip`);
it has no key of its own, and a line cannot be selected.

### Agents

View `6` lists the rows whose `meta.kind` is `agent`: sessions or tasks that a
tool runs for you. They are grouped by `meta.bucket` (`needs_you`, `working`,
`done`), and a row with no valid bucket goes to `NEEDS YOU` when its section is
`urgent` or `needs_reply`, else to `WORKING`. Newest first inside a group.
Each row shows the usual `where` and the age since `ts`, plus marks from the
row's `meta`: `live` (`meta.live` true) or `no session` (false; nothing when
absent), and `old rules` (`meta.rules_stale` true). The rows are the same
objects as in the other views, so the row menu, the keys and the undo work as
on any row. Agents honours the Feed's mute: an agent row that a Feed rule hides
(a `hide` rule, see [Feed](#feed)) is hidden here too.

A row may also send these optional `meta` keys (read defensively: missing or
the wrong type is absent): `display` (the name to show instead of `name`, up
to 40 characters), `live_state` (`working`, `blocked`, `done`, `error` or
`idle`), `blocked_kind` (`permission`, `question` or `auth`), `step` (the
current step, one line, up to 120 characters), `state_at` (epoch seconds, when
`live_state` last changed), `output` (the final summary, one line, up to 300
characters), `stalled` (true: no update for a while), `pane` (a pane exists: `V` peeks at it and `J` jumps to
it, see [Peek and jump](#peek-and-jump-v-j)) and `returnable` (the source would take a
comment back now: `B` shows on the row, and on the task row the agent is folded into, when it is `true`
and the source lists the `return` act; see
[Return a comment to an agent](#return-a-comment-to-an-agent-b)).

An agent row that waits for you (section `urgent` or `needs_reply`) is in the
Inbox as well, as any such row is. An agent row that does not (a `fyi` row:
working, queued, closed) is **only** in Agents, never in the Inbox and never in
the Feed.

### Review rows

When the memory store refuses a capture as a near-duplicate, the daemon writes
a `duplicate` event (see the [events source](#built-in-events-source)); the
inbox shows it under `REVIEW` in the Inbox, not under `I OWE`, because nobody
waits on you: it is the daemon asking you to look at something it did not do.
The row reads `Not saved: near-duplicate of <entry>`, and its detail pane lists
the skipped title, the source id, the matched entry and any owner actions the
daemon did not file.

- `d` dismisses the row: a local mark, like any `d`, with the 5 s undo. Nothing
  is sent anywhere.
- `D` copies a command-line hint and says so in a toast; it saves nothing, with
  or without `save:`. The hint is a template for the store's
  `add --force-new` with `--source-ids=` and `--title=` filled in (shell-quoted);
  run it in the memory store directory and add `--type`, `--date` and `--body`.
  `npx` may reach the network. `m` is not bound on these rows.

The `save:` command is not used here on purpose: it receives the row, whose text
is the review line, not the captured content, and the `duplicate` event carries
no body, so a forced save would write a junk entry. Saving the skipped capture
for real needs the daemon to recapture the source (future work).

A review row is in no other view and no Feed rule applies to it.

### Tasks

A command source may list open tasks next to its other rows. A task is an
ordinary v1 item (any valid `source`, `section` and `urgency`; `gist` is the
title) whose `meta` says so:

| `meta` key | |
| --- | --- |
| `kind` | `"task"` (this is what makes the row a task) |
| `task_type` | `"todo"` or `"decision"` (anything else reads as `todo`) |
| `due` | `"YYYY-MM-DD"` or `null` |
| `date` | `"YYYY-MM-DD"`, when the task was created (else the day of `ts`) |
| `people` | `[names]` |
| `tags` | optional `[strings]`, the task's tags (0.13.7). Missing, `null` or not a list means no tags, never an error: a source that has none sends nothing. Up to 20 are read; each is cleaned to one line (no control characters, no leading `#`), cut to 64 characters, and a repeat counts once |
| `evidence` | a string or `null` |
| `source_ids` | `[strings]` |
| `last_activity` | optional one line (up to 200 characters): the task's last activity, read by [Remind me](#remind-me) |
| `updated` | optional `"YYYY-MM-DD"` or epoch seconds: used for the last activity when there is no `last_activity` (`meta.last_seen_ts` is the next fallback) |
| `waiting_on` | optional string: who or what the task waits on (up to 60 characters). A tag `waiting` (reads as `someone`) or `waiting-<slug>` (`waiting-it-desk` reads `it desk`) says the same |
| `closed_on`, `closed_at` | optional `"YYYY-MM-DD"` and epoch seconds: the task was closed that day. A row with either is a closed row: read-only, and never overdue or due today. `closed_on` falls back to the local day of `closed_at` |
| `outcome` | optional string: the closing note of a closed row (one line, up to 300 characters) |
| `priority` | optional integer 0 to 4, 0 the highest; anything else reads as absent |
| `delegated_to` | optional string: the `id` of the agent row the task was handed to |

The optional keys are read defensively, like `tags`: a missing or wrong-typed
value is absent, never an error.

`link` is the item's own field. Task rows never appear in the Feed, in Waiting
or in the Inbox's URGENT, I OWE and NUDGE DUE. Their text is untrusted display
text and is cleaned like any other.

The Tasks view has six sections, empty ones hidden: `OVERDUE` (a todo due
before today), `DUE TODAY`, `THIS WEEK` (due in the next 7 days, or before the next `work_week.start` day when `work_week:` is set), `LATER`,
`DECIDE` (every decision, with or without a due date) and `NO DATE` (a todo
with no due date). Inside a section rows go by due date, then creation date.
"Today" is the local date and is recomputed on every refresh (and every 30 s),
so the sections are right across midnight. The tab shows the number of tasks
(todos and decisions) that are overdue or due today. The same tasks are in the
Inbox's `DUE TODAY` section.

A row reads `☐ title` (a todo) or `◇ title` (a decision), the due cell (`today`,
`2d late`, `Thu` for the next six days, `21 Nov`, `-`), the age in days since
`date`, and under it the people (up to two first names, then `+n`) and the
tags as `#tag` chips (0.13.7: `#ops #q1-plan`; a chip is cut to 16 characters
with `…`, and the chips that do not fit become `+n`; a task with no tags shows
no chips). An overdue row is drawn like an urgent one. The detail pane
(replacing the thread and draft panes) shows the title, type, due date,
created date, people, tags (all of them; no line for a task with none), the
evidence (wrapped) and the source ids. `o` opens `link`, or says "no link".

Keys on a task row (they use the [acts](#acts) protocol: the 5 s undo window,
the pending retry, the ops log `L`; the source must list the act in `acts:`,
and a source with no `acts:` is read-only: the keys say so):

| Key | Does | Sends |
| --- | --- | --- |
| `d` | a todo: closes it at once; a decision: asks `Decision:` (required, an empty or cancelled prompt sends nothing), then closes it | `close` `{"note": ""}` / `{"note": <decision>}` |
| `D` | a todo: asks `Outcome:`, then closes it (a decision: same as `d`) | `close` `{"note": <outcome>}` |
| `s` | due date picker, one key each: `1` Tomorrow, `2` Next Sunday (Next week with `work_week`), `3` +1 week, `4` Today, `5` Next work day (only with `work_week`, then always listed), then Pick date (`5`, or `6` with `work_week`; a typed date, see below) and No date (`6`, or `7` with `work_week`) | `due` `{"date": "YYYY-MM-DD" or null}` |
| `x` | drops it, with an optional `Reason:` (enter alone drops with none; esc cancels) | `drop` `{"note": <reason or "">}` |
| `#` | asks `Tags:` for a change, typed as `+foo -bar` (a bare `foo` or `#foo` adds; the case is folded). The prompt shows the tags the task has now; enter on text that is not a change stays open and says why; esc cancels | `tag` `{"add": [tags], "remove": [tags]}` |

**Pick date** takes `YYYY-MM-DD` or a shorthand (case-insensitive). The screen
stays open, with the accepted forms, on anything else, and refuses a day
before today.

| Typed | Date |
|---|---|
| `today`, `tomorrow` | today, the next day |
| `sun`, `Sunday`, `thu` (a weekday name or its 3-letter form) | the next such day after today; today's own weekday name means a week from today |
| `25/11`, `3.1` (`d/m` or `d.m`, day first) | this year, or next year when that day has passed (`29/2` only when this year or next has one) |
| `+3`, `+3d`, `+2w` | that many days (1-365) or weeks (1-52) from today |

**Tags** (`#`, 0.13.7) take words separated by spaces. A tag is lower-case
letters, digits and `-`, starting with a letter or digit (the memory store's
tag rule), at most 64 characters; at most 10 to add and 10 to remove in one
change, and no tag in both lists. A repeated word counts once. The row shows
the new tags at once, in italics, and the detail pane adds `(syncing)` under
them until the source took the op; the tags stay until the source's list was
fetched after it took the op (like a due date). A conflict or a lost op takes
them back; a failure kept for a retry keeps them until it settles. The source
applies the op
as: the current tags without `remove`, then `add` at the end (a tag that is
already there stays where it is; removing one that is not there is not an
error). `tag` is a change, not a state, so a `tag` op that waits for a retry is
never replaced by a newer op on the same task. It is trimmed instead: the
tags a newer `tag` op on the same task adds or removes are taken out of the
older pending op's lists (and the op is dropped when nothing is left), so a
late retry cannot bring back a tag you removed since. It has no inverse in the
ops log.
The key is `#` because the letters are taken; the footer shows `# tags` and the
row menu `Tags…` only on a task whose source lists `tag`.

"Today" and the typed `today` set the due date only: no time, no hiding.
`Next work day` is the first day after today that is one of the `work_week`
work days (`start` and the `days - 1` days after it): with `sunday` and `5`, on
a Thursday it is Sunday.

### The staged layout

With `tasks: {layout: stages}` view `3` is grouped by whose move it is, and a
task that was handed to an agent is one row with the agent on it. Without the
setting the view is the date layout above, unchanged. The stages, in this
order (empty ones are hidden):

| Stage | Holds |
| --- | --- |
| `NEEDS ME` | an agent that is blocked or in error (`blocked: permission`, `blocked: question`, `blocked: auth`, `error`; the oldest first), an agent that finished (`meta.state` `completed` or `done`) and waits for a sign-off (`sign off`), a note an agent queued for your approval (`approve note`), and every decision (`decide`). Decisions due today or overdue come before sign-offs, the other decisions after them (by due date, then age) |
| `MINE` | the other todos: overdue (oldest due first), due today, then by `meta.priority` (0 first), due date (none last) and creation date |
| `DELEGATED` | a todo or an agent that is still running. An idle, unfinished agent (or one whose `live_state` is `done` while its card is not completed) stays here; it shows `idle 12m` and turns to the warning colour after `tasks.stall_min`, or at once when the row sends `meta.stalled: true`. Stalled ones first, then the longest running |
| `WAITING ON OTHERS` | a todo with `meta.waiting_on`, or a `waiting` or `waiting-<slug>` tag: `waiting 6d` (the age of the task); the oldest first |
| `DONE TODAY` | a task row closed today (`meta.closed_on`; `closed 09:12` from `meta.closed_at`) and an agent row closed today (a closed agent row is one with `meta.bucket: done`; the day is `meta.closed_at` when sent, else the row's own time); newest first |

A row goes to the first stage whose rule fits, in the order of the table of
rules: closed today, then an agent that is blocked or in error, then an agent
that finished, then a decision, then a running agent, then waiting, then
mine. An agent also waits for you when its row has no `live_state` and the
Agents view would list it under `NEEDS YOU` (`meta.bucket` `needs_you`, else
the section `urgent` or `needs_reply`); a `live_state` of `working` always
wins over that.

**The join.** An agent row is folded into a task row when its
`meta.source_key` is the task's id (the task launcher writes it), or when the
task's `meta.delegated_to` is the agent row's id. Per task the newest open
card is shown, else the newest finished one. A closed card joins only a
closed row; a closed row never folds a card that is blocked, in error,
running or waiting for a sign-off. An agent that waits for you is never
folded away: when it is not the card shown on its task row, or its task is
not listed, it is a row of its own. The agent rows stay normal rows in view
`6`, and in the Inbox when they wait for you; only view `3` folds them. An
agent row that no task claims is a row of its own (`●`).

A row whose `meta.kind` is `agent_note` (a note an agent queued for your
approval; `meta.name` is the agent) counts as an agent row for the stages
only: it is a `NEEDS ME` row of its own, never folded into a task, and the
other views list it as before.

A row reads like a task row, with the stage cell (`sign off`, `decide`,
`blocked: permission`, the due cell, `waiting 6d`, `closed 09:12`) where the
due cell was. Under it the agent chip (`▶ name · role · state · "step"`, the
card's `meta.display` when it sends one), the people and the tags. The detail
pane adds, each only when it has something to show: `Stage`, `Agent` (name and
role), `Model`, `State` (the live state and its age), `Step`, `Output`,
`Waiting on`, and `Closed` with the `Outcome` for a row closed today.

A row closed today is read-only: `d`, `D`, `s`, `x` and `#` say so and send
nothing, and the footer and the row menu leave them out. A closed row never
counts as overdue or due today, and the date layout does not list it.

**Workstreams.** `f` opens a picker: `All`, then the tags found on the rows of
the view with how many rows carry each (the `tasks.workstreams` tags first, in
that order; the other tags marked `other` when some are configured). The
choice filters the view and shows as `[#tag]` in its title; `esc` or `f` then
`All` clears it. It is saved in the state file (`prefs`). A joined agent
follows its task's tags; an agent row with no task has none and shows only
under `All`. The first tab number does not follow the filter.

A row closed today may carry no tags, so a workstream filter hides it.

**The tab.** `3 Tasks 3 · 2 due`: the rows in `NEEDS ME`, then the open todos
and decisions that are overdue or due today (the number the date layout
shows).

### Remind me

`m` on a task (or `Remind me` in the command palette, `ctrl+p`) fills the Detail
pane with the task's context. It is read-only: nothing is sent, marked or
saved. `m` or `esc` closes it (one `esc`, even from the card, and focus is back
on the list), and moving to another task does too. (On any
other row `m` still saves to memory.)

- **Source**: what each `source_ids` entry points at (`Slack thread`,
  `calendar event`, `email`, `meeting recording`, `doc`, `Fibery`, `memory
  entry`, else `source`), with the id; and `In memory: <id>` when the task is
  already in memory.
- **Date**: the creation day (`meta.date`) and its age. **People**:
  `meta.people`. **Activity**: `meta.last_activity`, else `meta.updated`, else
  `meta.last_seen_ts`.
- **Original words**: `meta.evidence`, quoted in up to six lines.
- **Related**: the answer of the [context command](#context-pane-c) for the task, run
  in a worker with a `Loading related items…` line and cached with the Context
  pane's cache (the two share one fetch). Without `context:` the card says so;
  a failed command shows its one-line reason; an answer with no lines says
  `No related items found`.

A part the source did not send is named, never left blank: `source not
recorded`, `date not recorded`, `people not recorded`, `last activity not
recorded`, `original words not recorded`.

After an `ok` the row leaves the list (`close`, `drop`: a local done mark) or
moves section (`due`: the new date is kept in memory until the next list
refresh, which is the source's truth). A conflict, a failure and a shadow
answer behave as for any act; a conflict takes the date or the mark back with
the toast "The task changed since you looked; refresh". In the ops log `u` on a
`close` or `drop` sends `reopen`; on a `due` it sends `due` with the date the
row had before. The `act` request for a task carries `meta` with the `due` the
user saw. Example source:

```yaml
sources:
  - name: tasks
    type: command
    argv: ["~/bin/my-task-source"]
    acts: [close, drop, due, tag]    # tag: 0.13.7, optional
```

A source that sends no `meta.tags` and does not list `tag` behaves exactly as
before: no chips, no `#` key.

### Feed

The Feed lists every `fyi` row of every source, grouped by routine: the
event's `routine` (`meta.routine`) for the built-in events source, the source's
name for a `command` source. Rows of the events source older than
`feed.window_h` (default 24) age out of it (they are time-based events);
`A` (show all) brings them back for the session. Rows of a `command` source
never age out: they are state (an open item listed as `fyi`) and stay while the
source lists them. An active alert (a daemon alert whose key is still in
`state/alerts.json`, not resolved) is never aged out and no `hide` or `digest`
rule takes it out of the Feed ("Active keys are always listed"). Entering the
Feed clears a source filter set in another view; `f` is the routine filter
there. The left pane
lists the routines with their counts, then the muted rows; `f` cycles the
routine filter (`esc` clears it), `tab` moves to the thread pane and
`enter` opens the [row menu](#the-row-menu-enter).

The routine `saved to memory` holds what the daemon saved (see
[Saved view](#saved-view)); `S` jumps to it.

`feed.rules` in `inbox.yaml` decides what happens to a row. Rules are tried in
order and the first match wins; a row no rule matches is shown. Every key of a
rule must match.

```yaml
feed:
  window_h: 24
  rules:
    - {routine: calendar-cache, kind: rsvp, action: hide}
    - {routine: sheet-watch, action: digest}
    - {routine: calendar-cache, kind: cancel, starts_within_h: 24, action: inbox}
    - {routine: calendar-cache, title_regex: "^Weekly", action: hide}
```

| Match key | Matches |
| --- | --- |
| `routine` | the row's routine (see above) |
| `source` | the item `source` (`calendar`, `email`, `sheet`, ...) |
| `kind` | the event kind (`meta.kind`: `new`, `update`, `cancel`, `rsvp`, ...) |
| `title_regex` | a regular expression searched in `meta.title` (else the gist), case-insensitive |
| `starts_within_h` | a calendar row whose start is within that many hours from now (not one that has begun) |

| `action` | Effect |
| --- | --- |
| `show` | keep the row; later rules do not see it |
| `digest` | fold the routine's rows of one local day into one row (`3 changes · ...`). Marking it done (or snoozing it) marks every row it stands for; its thread lists them. |
| `hide` | leave the row out of the Feed. It is counted in the muted list. |
| `inbox` | promote the row into the Inbox view, under `URGENT` |

The Feed re-applies the rules and the window against the clock every 30 s,
with the same timer whether the sources are refreshed by change (`units`) or
by the single fetch; no file is read for that, so `starts_within_h` and the
window follow the clock between refreshes. `show_rsvp_replies: false` (the default) keeps working: those
calendar rows are left out when the events are read, as a `hide` rule would.

**On a Feed row.** `x` opens the mute picker: what to mute (*this kind from
this routine*, *everything from this routine*, or *titles like this*: the
first words of the title, digits generalised) and for how long (1 day, 1 week,
always). `-` ("less like this") adds a rule for the same routine and kind that
`digest`s instead of hiding, with no end. `M` opens the rules screen: the rules
of `inbox.yaml` (read-only) and the ones made with `x` and `-`; `space` switches
a rule you made off and on, `delete` removes it. A mute is a rule like any
other, with an optional end time. A mute made on a digest row uses its newest
row; on a saved-to-memory row it is refused.

**Digest rows.** A digest row has no draft or actions of its own. `d` and `s`
mark every row it stands for; `o` opens the link the rows share (a digest has a
link only when its rows have exactly one); `y` copies it; `x` and `-` make a
rule from its newest row. Every other key does nothing and says so. With a `/`
text filter or an `f` source filter on, the digest shows only the rows that pass
it, and `d` and `s` mark only those.

The rules made in the UI are stored in `state/inbox-state.json`
(`prefs.feed_rules`), never in `inbox.yaml`, and are tried before the rules of
the file, so a mute you make wins over a file rule. They are kept like the
other display choices (not pruned, 100 at most, malformed entries ignored).
A rule whose end time has passed is dropped the next time a rule is added,
before the cap of 100 applies. An older inbox (0.8.x) does not know the
entry and drops it the next time it writes the state file.

### Health

The strip under the tab bar and the Health view read the same snapshot:
the state of the daemon, read-only, from the code behind `daemon.py status`
(the tick log `logs/run.log`, the routine files, `state/schedule.json`, the
usage log `state/claude-usage.jsonl`, `state/budget.yaml`,
`state/alerts.json` and `state/invalid-routines.json`). It is read in a worker thread every 30 s and on `r`, and
cached by the mtimes of the log, the alert file and the usage log (and the
schedule and routine files), with a full re-read at most every 5 minutes so the
scheduler state still moves; the UI thread does no file I/O for it. Nothing is
written. A routine group is the text before the first `-`, `_` or `.` of the
routine ids (`slack-mcp` and `slack-direct` are `slack`).

The strip shows one cell per group: `✓` ok with the age of the last good run,
`⚠` attention (the first issue, or the cause of its alert), `✗` failing (with
the cause of its alert when it names one) and `◌` busy (grey: running now, or
the previous run still going), then the day's spend as `$spent/$cap`, then the
heartbeats. A cell that does not fit is cut with `…`.

Two things a routine's last tick result cannot show are read from elsewhere
(a routine that stops being run leaves that result as it was):

- **Skipped routines.** The scheduler validates every enabled routine on its
  own each tick. One that fails (for example the 0600 check on the Claude
  config file it names) is skipped for that tick and the others still run; its
  reason is recorded in `state/invalid-routines.json`. Health shows it as
  `failing`, noted `not running: <reason>`, whatever its last tick said. A
  config file that cannot be read at all (not YAML, not a mapping, a duplicate
  id) is not per routine: it still fails the whole tick, and the log says
  `global config error`.
- **Stale routines.** A routine whose last good run is older than 3 times its
  interval (`schedule.every`) shows `⚠ attention`, noted `stale: last ok 16h
  ago`, even when that run was ok. The age is awake time (gaps between ticks
  of at most 30 minutes, as the alert streaks count it), so sleep is not
  staleness; a scheduler that stopped ticking is shown by the title's last
  tick instead. A routine that never ran, or whose last result was not a good
  run, is not judged by age.
- **Global config error.** When the last tick could not load the routines at
  all, NEEDS YOU shows `global config error, no routine can run: <why>` until
  a tick loads them again.

The Health view shows: `NEEDS YOU` (each active alert that is not only a benign
run state: its routine, the `cause`, how long ago it began, the `last_error` and
the `remedy` when the alert carries them, otherwise the alert's title; and one
row per skipped routine, `<routine> is not running: <reason>`, with the
`chmod 600 <path>` fix when the reason is a file-mode error), the
routine table (state, schedule, last run, last capture, note), `CONNECTORS`
(from the usage log: failing since a call failed, else ok), the spend and the
heartbeats. Its title shows whether the scheduler is armed, the last tick and
the spend.

`health.heartbeats` in `inbox.yaml` adds a cell for a file that a process
touches while it is alive:

```yaml
health:
  heartbeats:
    - {name: poller, path: state/poller.alive, stale_min: 10,
       hours: "sun-thu 09:00-19:00"}
```

| Key | Meaning |
| --- | --- |
| `name` | the label (1 to 24 characters of `[\w.-]`, unique) |
| `path` | the file (`~` expands; a relative path is under the base directory) |
| `stale_min` | 1 to 10080: the cell is `✓` while the file's mtime is newer than this many minutes, `⚠` otherwise (also when the file is missing) |
| `hours` | optional, local time: `[days ]HH:MM-HH:MM`, days as `mon`, `mon-fri`, `fri-mon` (wraps) or `mon,wed`; an end before the start crosses midnight. Outside the window a stale file is not a warning (the cell stays `✓`, noted `off hours`). |

At most 10 heartbeats. The files are only `stat`ed.

## Keys

Five verbs carry the day: `a` approve, `d` done, `s` later, `t` task and `o`
open. `enter` opens a menu of everything else the selected row can do. The
footer shows at most these hints (seven at most; the last two, `enter more` and
`? help`, always stay, so a crowded footer drops `J jump` first, then `B return`):

| Hint | Shown when |
| --- | --- |
| `a <label>` | the row has an approve action: `send` (a reply), `accept` (an invite), `nudge` (a waiting row), `ack` (a calendar, recording or alert row) |
| `d done` | always (on a task row only when its source lists `close`) |
| `s later` | always (on a task row only when its source lists `due`) |
| `# tags` | on a task row whose source lists `tag` |
| `t task` | `task_launcher:` is set and the row can start a task (not a digest, saved, review or agent row, an invite or an alert, and not a row whose task is still running) |
| `o open` | the row has a link, or `slack_open:` gives it one, or the task started from it has finished and has a report link |
| `B return` | the row's agent has `meta.returnable: true` and its source lists `return` (an agent row, or a task row with an agent folded into it or started from it) |
| `J jump` | `pane:` is set and the row has a pane (see [Peek and jump](#peek-and-jump-v-j)) |
| `enter more` | always (with `pane.enter: jump`, on an agent row with a pane: `enter jump` and `. menu`) |
| `? help` | always |

What the three verbs do by row:

| Row | `a` | `d` | `s` |
| --- | --- | --- | --- |
| Slack ask (I OWE) | send the reply (confirm first) | done; with `close_outcome: true` on the source, asks `Outcome:` first and sends it with the `close` | snooze |
| Waiting | nudge (confirm first) | done; with `close_outcome: true`, asks `Outcome:` first | snooze |
| RSVP (a pending invite) | accept | done | snooze |
| Todo | none | close now | due date |
| Decision | none | asks for the decision, then closes | due date |
| Agent card (a `meta.kind: agent` row of a command source with `acts:`) | ack | done; also `close` at the source (when the source supports it) | snooze; also `snooze` at the source (when the source supports it) |
| FYI | none | dismiss | snooze |
| Alert | ack | done | snooze |

### The row menu (`enter`)

`enter` on a row of the queue (in any of the five list views) opens a popup
that lists only the actions valid for that row, each with its key and a label.
It calls the same methods as the keys, so nothing about an action changes.

- A key runs its entry (`D` on a todo is "Done with outcome…", on a Slack ask
  "Draft for me", on a REVIEW row "Copy a save hint"; a nudge shows `a / n`).
- The arrows (or `j`/`k`) and `enter` pick the highlighted entry.
- `/` filters the entries by text; the first `esc` clears the filter, the next
  closes the menu. `esc` runs nothing.
- It lists, when valid for the row: approve (`a`), RSVP decline and tentative
  (`X`, `T`), edit (`e`), done (`d`), snooze or due date (`s`), draft for me
  (`D`), polish (`P`), react (`E`), the source's acts (`w` waits on, `!`
  relay, `B` return a comment to the row's agent, `x` mute the conversation), in the Feed `x` mute, `-` less like this
  and `M` rules, on a task `x` drop, `#` tags (when its source lists `tag`) and `m` remind me, open (`o`), copy (`y`,
  `Y`), save to memory (`m`, only when `save:` is set and the row is not in
  memory yet), context and summary (`c`, `C`, `i`, `I`, only when configured),
  `R` on an alert, every `actions:` entry of `inbox.yaml` under its own key,
  and `u` undo while something waits out its window. What is not configured
  is not listed. With a task launcher: `t` "Start a task…" on a row that can
  start one, and on a row a task was started from `>` "Go to task" (its row in
  the Agents view; `>` also works on the row itself); when that task has
  finished, `o` is "Open task report" and `<` "Open the source link" (a symbol
  key, so no `actions:` letter can clash with it).
- The `ctrl+p` palette starts with a "This item" group: the same entries,
  then the rest of the commands. Settings and rare toggles (`b` Hebrew order,
  `v` thread order, `L` audit log, copy section as Markdown, `ctrl+t` theme)
  are only in the palette and the help, and keep their keys.
- `tab` switches pane. On a Feed row `tab` moves to the details (`enter`
  used to; it opens the menu now).
- `.` opens the same menu on any row. It matters with `pane.enter: jump`,
  where `enter` jumps on an agent row that has a pane (see [Peek and
  jump](#peek-and-jump-v-j)).
- On a row that has a pane (with `pane:` set) the first entry is `J` "Jump to
  pane", and `V` "Peek at pane" is listed under Open and copy.

Every key listed below still works as before.

`1`-`6` switch the view, `j`/`k` move, `g`/`G` ends, `[`/`]` previous and next
group, `tab` switches pane, on a task row `d`, `D`, `s`, `x`, `#` and `o` (see [Tasks](#tasks)),
`/` fuzzy filter, `f` source filter (routine filter in the Feed), `a` approve or ack, `e` edit draft,
`d` done, `s` snooze (both also tell a source that lists `close` / `snooze`), `n` nudge (without a stored draft, a template on an acts source), `o` open link (the Slack thread with `slack_open:`, in a desktop app with `open_with:`), `u` undo, on a pending invite
`a`/`X`/`T` accept, decline or answer tentative (needs `rsvp:`), `m` save to
memory by hand (needs `save:`; on a REVIEW row `d` dismisses and `D` copies a save hint; the daemon saves on its own, `◆` marks what is already in memory), any key set in `actions:`
(needs `actions:`), `E` react to the message (needs `react:`), `P` polish the draft (needs `polish:`), `a`/`n` also send to Slack, place a Slack draft or copy for Slack when `send:` or `copy:` is set (inside the confirm screen: `y` send, `d` draft, `c` copy), `c` context pane (needs `context:`), `C` fetch its
context again, `i` AI summary and `I` a new one (needs `summary:`), `r` refresh
everything now (inside the context pane, fetch its context again),
`R` show or hide resolved alerts, `A` show all (see below), `S` the Feed's
saved-to-memory routine, in the Feed `x` mute, `-` less like this and `M` the
rules, `y` copy the item, `Y` copy its group,
`w` waits on, `!` relay, `B` return a comment to an agent and `D` draft for me, and in a row whose source lists `mute` `x` also mutes the conversation (all in [Acts](#acts)),
`L` audit log (the ops log with acts on), `b` Hebrew order, `v` thread order (newest or oldest first;
saved), `ctrl+t` theme, `ctrl+p` palette, `?` help,
`q` quit. With `pane:` set, `V` peeks at an agent's pane, `J` jumps to it and
`.` always opens the row menu (see [Peek and jump](#peek-and-jump-v-j)).

Up to 0.8 `1`-`4` jumped to a section and `S` opened a Saved screen; `[`/`]`
and the Feed replace them.

In every text field (the `/` filter, the snooze, note, due-date and task
fields, the draft editor) `alt+left` / `alt+right` (Option on macOS) jump a
word, `alt+shift+left` / `alt+shift+right` select by word, `alt+backspace`
deletes the word to the left and `alt+delete` the word to the right (since
0.13.4). `ctrl+left` / `ctrl+right` do the same jumps. Option+Backspace
usually reaches the terminal as `ESC DEL`, which was already `ctrl+w` (delete
the word to the left); the `alt+backspace` binding matters for terminals that
send CSI u (kitty) keys.

### Start a task (`t`)

`t` starts a task session from the selected row, through your
[task launcher](#task-launcher-protocol). Without `task_launcher:` it only says
`no task launcher configured` and nothing changes. A row that cannot start one
(a digest, saved or review row, an agent row, an invite, an alert, or a row
whose task is still running) says why.

1. **The modal** opens at once, with local defaults, whatever the launcher does:
   - **Name**: a slug of the row's title (`a-z`, `0-9`, `-`, up to 41
     characters), with `-2`, `-3` added when a card or a launch of this session
     already has it. It can be edited.
   - **Role** chips, picked with `1`-`9`. The default is the first of your
     `roles` that matches the row: a pull or merge request link gives
     `reviewer`, a decision task gives `analyst`, anything else `researcher`;
     a configured list that lacks that name starts on its first role.
   - **Model** (`m`) and **effort** (`e`) chips: the first stop is `default`
     (the launcher decides); each key moves to the next one.
   - **Goal**: one editable line, filled from a template at once (`Look into:
     <title>`, `Review: <title>`, `Recommend a decision on: <title>`).
   - **Acceptance**: a read-only line, collapsed; `a` expands it. Empty until a
     draft fills it.
   - **Persona** (an editable line, `p`) and **brief** chips (`t`) appear only
     when the draft returned them.
   Nothing has the focus at first, so the keys above are chip keys; `n`, `g` and
   `p` jump into the name, goal and persona lines, `tab` moves on (and back to
   the chips), `enter` starts the task from anywhere and `esc` cancels.
2. **The draft.** As the modal opens, one background `draft` call asks the
   launcher to improve the fields. When it returns, only the fields you have
   **not** touched are filled (a field you typed in or picked with a key is
   yours); the modal's status line says `draft ready` or `no draft: <why>`, and
   the local defaults stay. `enter` works before it returns: the launch then
   uses what the modal shows, and the draft is stopped.
3. **Launch.** `enter` queues the launch with the usual 5 s undo window (`u`
   undoes; `q` inside it cancels, nothing runs). After it, the `launch` call
   runs once in a worker thread: a success is a toast (`Task started`), a
   failure a toast with the first line of the launcher's message
   (`Task not started`), and an unclear result a warning (`Task may have
   started`). The row stays in the queue either way. After a success or an
   unclear result `t` on that row is refused ("was just started from this
   row") until an agent row with that `meta.source_key` shows up, or 5 applied
   refreshes pass without one; this keeps a slow card from being launched
   twice.

**The badge.** A row that a task was started from shows `▶ <name> · <role> ·
<state>` after its title. It comes from the agent rows, not from the launch: an
agent row (`meta.kind: agent`) whose `meta.source_key` equals the row's `id`
gives that row its badge, so it follows the card (and goes when the source stops
listing it). The agent row's `meta` supplies `name`, `role` and `state` (the
row's sender and its bucket stand in when a source leaves them out; a state of
`completed`, or the bucket `done`, is a finished task and the badge turns
green). With several agent rows for one key, the newest open one wins. A new
task from a row whose task is still running is refused; from one whose task has
finished it is allowed.

Badges do not need `task_launcher:`: any source that lists agent rows with a
`meta.source_key` gets them, and a source you configured that emits
`meta.kind: agent` rows with a `source_key` can put a badge on any row and, for
a finished one, point `o` at its link (only a plain http(s) link is opened).
Sources are your own commands, so this is as trusted as they are.

**Go to task and the report.** On a row with a badge, the row menu has `>` "Go
to task": it opens the Agents view on that agent row. When the task has
finished and the agent row has a valid link, `o` on the original row opens that
link (the task's report); `<` in the menu opens the original row's own link.
`>` is bound on the queue as well, so `>` on a badged row goes to its task
without the menu.

### Show all (`A`)

`A` toggles "show all": while on, the header shows `all`, Feed rows older than
`feed.window_h` are listed, and every `command`
source with `supports_all: true` is polled as `<argv> list --all`; other
sources are unaffected. It polls at once, is off at every start and is never
saved. Items revealed by the toggle do not raise "new urgent" alerts.

### Copying

Copying uses the terminal clipboard escape (OSC 52), so the terminal must
allow it (iTerm2: "Applications in terminal may access clipboard"; it does not
work in macOS Terminal). The text is built from the item's own logical
strings, never from the bidi-reordered display and never with markup.

- `y`: `sender — where — gist`, then the link on its own line when there is one.
- `Y`: every item in the focused item's section as the screen lists it
  (filters applied), one per line: `sender — where — gist`, plus ` — link` when
  there is one.
- Palette: "Copy item", "Copy section", "Copy section as Markdown" (one
  `- **sender** (where): gist [link](url)` line per item; Markdown specials
  in the text are escaped).
- Mouse: a drag in the thread or draft pane selects text and stays inside
  that pane; `ctrl+c` copies it. The queue is a Textual `OptionList`, which
  does not support selection (it draws lines without text offsets), so use
  `y`/`Y` there. In visual bidi mode mouse selection is off in both panes
  (the screen text is already reordered); `y`/`Y` still copy logical text.

## Versioning

The inbox has its own version, separate from the rest of the daemon, in
`workspace_daemon/inbox/__init__.py` (`__version__`). It follows
[SemVer](https://semver.org) and covers the inbox UI and its source protocol.

- PATCH: fixes.
- MINOR: new features, keys or settings.
- MAJOR: breaking changes to the item format, the source protocol or the config.

Every PR that changes `workspace_daemon/inbox/` adds an entry to
[inbox-changelog.md](inbox-changelog.md) under `[Unreleased]`, or bumps
`__version__` with a matching new heading. At release time the version is
bumped and `[Unreleased]` is moved under the new heading. Releases are tagged
`inbox-vX.Y.Z` on main after the merge.

CI enforces this on pull requests: `tools/check_inbox_version.py BASE_REF`
fails when any file under `workspace_daemon/inbox/` changed since the merge
base but neither `__version__` nor `docs/inbox-changelog.md` did.

The Item format has its own `v` field (currently 1), independent of the app
version. `workspace_daemon/__init__.py` has a `__version__` too: that is the
daemon's version, separate from the inbox's. `daemon.py inbox --version`, the
header and the help overlay show the inbox version.

## Safety model

- Nothing is sent as a reply unless `send:` is configured (0.6.0): without it
  the confirm modal, undo window and quit-cancels-sends only run in `--demo`
  and `LocalActions` refuses. With it the send follows the RSVP pattern (see
  "Slack send").
- Draft in Slack is a Slack write like send (pinned, one call, never retried,
  undo window) but never marks the item done; Copy for Slack makes no tool call
  at all. `send.mode` decides which of send and draft exist; the send call
  itself is refused in mode `draft`.
- The writes (RSVP, save, send, draft, react, custom actions) are off until configured, always confirm
  first (Cancel focused), wait out the undo window, are cancelled by quitting
  inside it, and run in a worker. RSVP, send and react can only make the one pinned tool call
  with exactly the pinned arguments, once and never retried (a send's
  destination comes only from the validated `meta.reply_to`); save passes the
  item as JSON on stdin, never in argv or in a prompt. A running write counts in
  the quit guard and results reach the UI without blocking it.
- Polish never sends: its tone call is read-only and pinned, its rewrite has no
  tools, and the result is only text you accept, edit or cancel.
- The Context pane and the summary are read-only and never ask for
  confirmation. The context command is yours and must be read-only; the summary
  runs the bridge with no tools at all and treats item text as data.
- Peek and jump (`pane:`) are read-only and never ask for confirmation. `V`
  reads the screen of an agent's pane every few seconds, one call at a time,
  only while its pane is open and the row stays selected; the text is cleaned,
  capped, kept in memory for that row only, dropped on a selection change, on
  close and when the terminal loses focus, never written anywhere and never
  given to a model (`i`, `I`, `D`, `P` and the outcome pre-fill do not see it).
  `J` only focuses: it types nothing and changes nothing, so it has no confirm,
  no undo window and no mark. The `pane:` command is yours and must obey that;
  it runs without a shell, gets the item on stdin only, and a timeout or quit
  stops its whole process group.
- Every action lands in the audit log (`L`).
- Acts (0.10.0) are off until a source lists `acts:`. They go out only after
  the undo window, from a worker, to the command you configured, with the item
  as JSON on stdin; a retry reuses the op id and never runs on the UI thread.
  `D` makes a no-tools bridge call over the thread and never sends;
  `done_reaction` uses the pinned react call.
- `return` (0.15.0) sends your own one-line comment to the source of an
  agent row. It is the strictest act: required, plain text, one line, shown
  only on a row the source marks `returnable`, cancelled by quitting inside
  the undo window, never written to the pending file, never retried, with no
  inverse, and its text is kept out of the ops log, the audit rows and the
  toasts. The inbox only sends it; the source checks again and decides.
- The outcome prompt (0.13.1) sends only the text you accepted, after the undo
  window, as the `outcome` arg of a `close`. Its model pre-fill has no tools,
  treats the thread as data, runs with an 8 s timeout, and never fills over
  what you typed or sends anything by itself.
- Task keys (0.12.0) use the same acts path: a task source with no `acts:` is
  read-only, a write goes out only after the undo window and `L` can undo it
  (`reopen`, or `due` with the old date). The inbox has no shadow mode for
  tasks of its own; a source may still answer `shadow`.
- `open` launches plain `http(s)` links, and with `slack_open` the template's
  `slack://` or `https://` URL (built only from validated ids). With
  `open_with`, a matching `https` URL runs `open -a <app> <url>` as an argv
  list (no shell); the app name is validated at load time.
- Sources run with your privileges: only configure commands you trust.

## Keeping private data out of the repo

`tools/privacy_check.py` scans tracked files; see the README ("Tests") for the
local denylist and the pre-commit hook. Demo and fixture data must be invented.
