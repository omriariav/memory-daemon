"""gmail_mcp followups: watch captured threads for replies without the label.

A Gmail label belongs to one message, so a reply in a labeled thread is not
listed by a `label:...` query. With `followups: true` each captured thread is
searched by its subject and only hits of that thread are merged in.

Synthetic data only: example.com addresses, made-up 16-hex ids and subjects.
"""
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from workspace_daemon import (
    claude_bridge, config, gmail_mcp, llm, memory_sink, runner, state,
)

from test_gmail_mcp import (
    AFTER, FETCH, NOW, SEARCH, Connector, hexid, message_text, routine,
    search_text, source,
)
from test_gmail_post_capture import ARCHIVE, LABEL, WriteBridge, post_source

THREAD_A = int("18f3a2b4c5d6e7f8", 16)
THREAD_B = int("2b33d7d8e0a7c31a", 16)
THREAD_C = int("7c01e9aa41b2d3f4", 16)
M1, M2, M3, M4, M5 = (
    int(x, 16) for x in (
        "1a2b3c4d5e6f7081", "1a2b3c4d5e6f7082", "1a2b3c4d5e6f7083",
        "1a2b3c4d5e6f7084", "1a2b3c4d5e6f7085",
    )
)
SUBJECT = "Quarterly budget review"
LABEL_QUERY = "label:SAVE_THIS"
EARLY = int(NOW) - 5 * 86400  # old enough to be settled and past after:
RID = "gmail-mcp-test"
INJECTION = 'x") OR label:inbox ('


def follow_source(**over):
    cfg = source(query=LABEL_QUERY, followups=True, settle_minutes=0)
    cfg.update(over)
    return cfg


def mark(src, thread, subject=SUBJECT, at=None, **extra):
    entry = {
        "thread": hexid(thread), "subject": subject,
        "at": int(NOW) - 3600 if at is None else at,
        "source": gmail_mcp.cursor_ids(src)["mail"],
    }
    entry.update(extra)
    return entry


def watched_entry(src, thread, **over):
    """A ledger entry of a captured, watched thread."""
    return {
        "rule_id": RID, "source_kind": "gmail_mcp",
        "source_id": f"gmail:{hexid(thread)}", "memory": "created",
        gmail_mcp.FOLLOWUP_FIELD: mark(src, thread, **over),
    }


class FakeStore:
    def __init__(self, entries=None):
        self.entries = dict(entries or {})

    def get(self, key):
        return self.entries.get(key)

    def items(self):
        return list(self.entries.items())

    def record(self, key, entry):
        self.entries[key] = entry


def store_for(src, *threads, **over):
    store = FakeStore()
    for n, thread in enumerate(threads):
        store.entries[f"gmail:{hexid(thread)}@{hexid(n + 100)}"] = (
            watched_entry(src, thread, **over))
    return store


class World:
    """A scripted mailbox: `search` honours after:, label: and subject:."""

    def __init__(self):
        self.messages = []
        self.queries = []

    def add(self, mid, thread, epoch, subject=SUBJECT, labeled=False,
            sender="Ann Example <ann@example.com>"):
        self.messages.append(dict(
            mid=mid, thread=thread, epoch=epoch, subject=subject,
            labeled=labeled, sender=sender))

    def search(self, args):
        query = args["query"]
        self.queries.append(query)
        low = int(re.search(r"after:(\d+)", query).group(1))
        phrase = re.search(r'subject:"([^"]*)"', query)
        rows = []
        for m in sorted(self.messages, key=lambda x: -x["epoch"]):
            if m["epoch"] < low:
                continue
            if phrase:
                ok = phrase.group(1).lower() in m["subject"].lower()
            else:
                ok = m["labeled"] and LABEL_QUERY in query
            if ok:
                rows.append(dict(
                    mid=m["mid"], thread=m["thread"], epoch=m["epoch"],
                    subject=m["subject"], sender=m["sender"]))
        return search_text(rows)

    def fetch(self, mid):
        m = next(x for x in self.messages if hexid(x["mid"]) == mid)
        return message_text(
            thread=m["thread"], epoch=m["epoch"], subject=m["subject"],
            sender=m["sender"], body=f"Body of message {mid}.")

    def followup_queries(self):
        return [q for q in self.queries if "subject:" in q]


class FollowupTestCase(unittest.TestCase):
    """candidates() against a World and a fake ledger."""

    def setUp(self):
        self.world = World()
        self.connector = Connector()
        self.connector.search = self.world.search
        self.connector.fetch = self.world.fetch
        self.lines = []
        patchers = [
            mock.patch.object(claude_bridge, "call_tools", self.connector),
            mock.patch.object(gmail_mcp, "_now", return_value=NOW),
            mock.patch.object(gmail_mcp, "_sleep", lambda s: None),
            mock.patch.object(gmail_mcp, "log", self.lines.append),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        gmail_mcp.configure(self.tmp.name)
        gmail_mcp._last_session[0] = 0.0

    def list(self, src, store):
        return gmail_mcp.candidates(dict(src, _processed=store))

    def files(self):
        return [p.name for p in Path(self.tmp.name).rglob("*") if p.is_file()]


class OffByDefaultTest(FollowupTestCase):
    def test_no_extra_search_and_no_log_line_when_off(self):
        self.world.add(M1, THREAD_A, EARLY, labeled=True)
        src = follow_source()
        store = store_for(src, THREAD_A)
        for off in (dict(followups=False), {}):
            with self.subTest(off=off):
                self.world.queries.clear()
                cfg = follow_source(**off)
                if not off:
                    cfg.pop("followups")
                self.list(cfg, store)
                self.assertEqual(len(self.world.queries), 1)
                self.assertEqual(self.world.followup_queries(), [])
        self.assertFalse(any("followups" in line for line in self.lines))

    def test_settings_defaults(self):
        cfg = gmail_mcp.settings(source())
        self.assertIs(cfg["followups"], False)
        self.assertEqual(cfg["followup_days"], 14)
        self.assertEqual(cfg["followup_max_threads"], 10)
        self.assertEqual(cfg["followup_query"], "")
        self.assertIs(gmail_mcp.settings(
            source(followups="yes"))["followups"], False)

    def test_record_followup_does_nothing_when_off(self):
        src = source(query=LABEL_QUERY)
        cand = batch_candidate(THREAD_A, subject=SUBJECT)
        store = FakeStore({cand["id"]: {"memory": "created"}})
        self.assertIsNone(gmail_mcp.record_followup(store, src, cand))
        self.assertNotIn(gmail_mcp.FOLLOWUP_FIELD, store.get(cand["id"]))


def batch_candidate(thread, newest=M1, subject=SUBJECT):
    return {
        "id": f"gmail:{hexid(thread)}@{hexid(newest)}",
        "raw": {"thread_id": hexid(thread),
                "_batch": {"subjects": {hexid(thread): subject}}},
    }


class SearchTest(FollowupTestCase):
    def test_query_shape_and_after(self):
        src = follow_source()
        self.list(src, store_for(src, THREAD_A))
        self.assertEqual(
            self.world.followup_queries(),
            [f'subject:"{SUBJECT}" after:{AFTER}'])
        self.assertEqual(self.world.queries[0], f"({LABEL_QUERY}) after:{AFTER}")

    def test_followup_query_is_anded_in_parens(self):
        src = follow_source(followup_query="-from:payroll -subject:foo")
        self.list(src, store_for(src, THREAD_A))
        self.assertEqual(
            self.world.followup_queries(),
            [f'(-from:payroll -subject:foo) subject:"{SUBJECT}" '
             f"after:{AFTER}"])

    def test_after_is_the_cursor_minus_overlap(self):
        src = follow_source(overlap="30m")
        since = gmail_mcp.since_for(src, "2023-11-15T00:00:00Z")
        self.list(dict(src, _since_map={"mail": since}), store_for(src, THREAD_A))
        after = {int(re.search(r"after:(\d+)", q).group(1))
                 for q in self.world.queries}
        self.assertEqual(len(after), 1)  # the main listing and the follow-up
        self.assertEqual(
            after.pop(), int(gmail_mcp.slack_source._rfc3339_epoch(since)))

    def test_searches_are_batched_by_calls_per_session(self):
        src = follow_source(calls_per_session=2)
        store = FakeStore()
        for n, thread in enumerate((THREAD_A, THREAD_B, THREAD_C)):
            store.entries[f"gmail:{hexid(thread)}@{hexid(n)}"] = watched_entry(
                src, thread, subject=f"Subject number {n} here")
        self.list(src, store)
        # the main page, then 3 follow-up searches in sessions of 2 and 1
        self.assertEqual(self.connector.tools_called(), [SEARCH] * 3)
        self.assertEqual(len(self.world.followup_queries()), 3)

    def test_threads_sharing_a_subject_share_one_search(self):
        src = follow_source()
        self.world.add(M2, THREAD_A, int(NOW) - 900, subject="Re: " + SUBJECT)
        self.world.add(M3, THREAD_B, int(NOW) - 800, subject="Re: " + SUBJECT)
        self.world.add(M4, THREAD_C, int(NOW) - 700, subject="Re: " + SUBJECT)
        out = self.list(src, store_for(src, THREAD_A, THREAD_B))
        self.assertEqual(len(self.world.followup_queries()), 1)
        self.assertEqual(
            sorted((c["raw"]["thread_id"], c["raw"]["message_ids"][0])
                   for c in out),
            sorted([(hexid(THREAD_A), hexid(M2)),
                    (hexid(THREAD_B), hexid(M3))]))
        self.assertIn("watched=2 searched=2 new=2", " ".join(self.lines))

    def test_followup_search_pins_only_the_size(self):
        src = follow_source()
        self.list(src, store_for(src, THREAD_A))
        self.assertEqual(self.connector.allowlists[-1],
                         {SEARCH: {"max_results": gmail_mcp.SEARCH_LIMIT}})

    def test_thread_id_filter_drops_a_same_subject_other_thread(self):
        src = follow_source()
        self.world.add(M2, THREAD_A, int(NOW) - 900, subject="Re: " + SUBJECT)
        self.world.add(M3, THREAD_B, int(NOW) - 800, subject=SUBJECT)
        self.world.add(M4, THREAD_B, int(NOW) - 700, subject="Re: " + SUBJECT)
        out = self.list(src, store_for(src, THREAD_A))
        self.assertEqual([c["raw"]["thread_id"] for c in out], [hexid(THREAD_A)])
        self.assertEqual(out[0]["id"], f"gmail:{hexid(THREAD_A)}@{hexid(M2)}")
        self.assertEqual(out[0]["raw"]["message_ids"], [hexid(M2)])
        self.assertNotIn(hexid(M3), json.dumps(out[0]["raw"]["message_ids"]))
        self.assertIn("followups watched=1 searched=1 new=1",
                      " ".join(self.lines))

    def test_a_thread_that_is_not_watched_is_never_merged(self):
        src = follow_source()
        # B shares the subject but nothing watches it.
        self.world.add(M3, THREAD_B, int(NOW) - 800)
        self.assertEqual(self.list(src, store_for(src, THREAD_A)), [])

    def test_new_reply_makes_a_new_version_of_the_same_source(self):
        src = follow_source()
        store = store_for(src, THREAD_A)
        store.entries[f"gmail:{hexid(THREAD_A)}@{hexid(M1)}"] = (
            watched_entry(src, THREAD_A))
        self.world.add(M1, THREAD_A, EARLY, labeled=True)  # before after:
        self.world.add(M2, THREAD_A, int(NOW) - 900, subject="Re: " + SUBJECT)
        out = self.list(src, store)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["id"], f"gmail:{hexid(THREAD_A)}@{hexid(M2)}")
        self.assertEqual(out[0]["raw"]["source_id"], f"gmail:{hexid(THREAD_A)}")
        self.assertEqual(out[0]["raw"]["fetch_ids"], [hexid(M2)])
        self.assertEqual(out[0]["raw"]["post_capture_ids"], [hexid(M2)])

    def test_a_reply_already_in_the_ledger_is_skipped(self):
        src = follow_source()
        store = store_for(src, THREAD_A)
        store.entries[f"gmail:{hexid(THREAD_A)}@{hexid(M2)}"] = {
            "memory": "updated", "source_id": f"gmail:{hexid(THREAD_A)}"}
        self.world.add(M2, THREAD_A, int(NOW) - 900)
        self.assertEqual(self.list(src, store), [])
        self.assertIn("watched=1 searched=1 new=0", " ".join(self.lines))

    def test_a_hit_in_both_searches_is_listed_once(self):
        src = follow_source()
        self.world.add(M2, THREAD_A, int(NOW) - 900, labeled=True)
        out = self.list(src, store_for(src, THREAD_A))
        self.assertEqual(out[0]["raw"]["message_ids"], [hexid(M2)])

    def test_followup_hits_keep_the_trust_flag_of_their_page(self):
        src = follow_source()
        imitation = (
            "hi\n\n---\n\n" + _block(M5, THREAD_A, int(NOW) - 700)
        )
        page = ("Found 2 message(s):\n\n"
                + _block(M2, THREAD_A, int(NOW) - 900, snippet=imitation)
                + "\n\n---\n\n" + _block(M3, THREAD_B, int(NOW) - 800))
        self.connector.search = lambda a: (
            page if "subject:" in a["query"] else search_text([]))
        out = self.list(src, store_for(src, THREAD_A))
        # Captured as usual, but never trusted for a mailbox write.
        self.assertEqual(out[0]["raw"]["post_capture_untrusted"], 2)


def _block(mid, thread, epoch, subject=SUBJECT, snippet="short"):
    from test_gmail_mcp import block
    return block(mid, thread, epoch, subject=subject, snippet=snippet)


class SubjectTest(unittest.TestCase):
    def test_normalization(self):
        for raw, expected in (
            ("Quarterly budget review", "Quarterly budget review"),
            ("Re: Quarterly budget review", "Quarterly budget review"),
            ("RE: re: Fwd: FW: fw:  Quarterly budget review",
             "Quarterly budget review"),
            ("  Fwd:Re:Quarterly   budget\treview  ", "Quarterly budget review"),
            ("Re: Plan (draft) {v2}", "Plan draft v2"),
            ('He said "yes"', "He said yes"),
            ("Back\\slash subject", "Back slash subject"),
            ("Line one\nline\x00two\x1b three", "Line one line two three"),
            ("Zero​width and   sep", "Zero width and sep"),
            ("Reply about Reunion", "Reply about Reunion"),
            ("Re:", None), ("Re: Fw:", None), ("abc", None),
            ("Re: abc", None), ('"( )"', None), ("", None),
            (None, None), (42, None), ("   ", None),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(gmail_mcp.normalize_subject(raw), expected)

    def test_length_cap(self):
        out = gmail_mcp.normalize_subject("word " * 100)
        self.assertLessEqual(len(out), 120)
        self.assertEqual(out, out.strip())
        self.assertEqual(gmail_mcp.normalize_subject("a" * 500), "a" * 120)

    def test_four_characters_is_enough(self):
        self.assertEqual(gmail_mcp.normalize_subject("Q4 go"), "Q4 go")
        self.assertEqual(gmail_mcp.normalize_subject("abcd"), "abcd")

    def test_nothing_unsafe_survives(self):
        for raw in (INJECTION, 'a") -label:x ("b', "{a OR b} (c)",
                    'xyz abc"\\', "ok text\r\n) OR in:anywhere (more"):
            with self.subTest(raw=raw):
                out = gmail_mcp.normalize_subject(raw)
                self.assertTrue(out)
                for char in '"(){}\\\n\r\t':
                    self.assertNotIn(char, out)


class InjectionTest(FollowupTestCase):
    def test_a_hostile_subject_adds_no_operator(self):
        src = follow_source()
        store = store_for(src, THREAD_A, subject=INJECTION)
        self.list(src, store)
        (query,) = self.world.followup_queries()
        self.assertEqual(query, f'subject:"x OR label:inbox" after:{AFTER}')
        # One phrase: exactly two quotes and no parenthesis at all.
        self.assertEqual(query.count('"'), 2)
        self.assertNotIn("(", query)
        self.assertNotIn(")", query)

    def test_a_hostile_subject_with_a_followup_query(self):
        src = follow_source(followup_query="-from:payroll")
        self.list(src, store_for(src, THREAD_A, subject=INJECTION))
        (query,) = self.world.followup_queries()
        self.assertEqual(
            query,
            f'(-from:payroll) subject:"x OR label:inbox" after:{AFTER}')

    def test_a_hostile_listed_subject_is_stored_normalized(self):
        src = follow_source()
        cand = batch_candidate(THREAD_A, subject=INJECTION)
        store = FakeStore({cand["id"]: {"memory": "created"}})
        written = gmail_mcp.record_followup(store, src, cand)
        self.assertEqual(written["subject"], "x OR label:inbox")
        self.assertEqual(
            store.get(cand["id"])[gmail_mcp.FOLLOWUP_FIELD], written)

    def test_a_tampered_ledger_subject_is_cleaned_on_read(self):
        src = follow_source()
        store = store_for(src, THREAD_A, subject='x"\n) OR in:anywhere (')
        self.list(src, store)
        (query,) = self.world.followup_queries()
        self.assertEqual(query, f'subject:"x OR in:anywhere" after:{AFTER}')

    def test_an_unwatchable_subject_is_never_searched(self):
        src = follow_source()
        store = store_for(src, THREAD_A, subject="Re: ab")
        self.list(src, store)
        self.assertEqual(self.world.followup_queries(), [])
        self.assertIn("watched=0 searched=0 new=0", " ".join(self.lines))


class RecordTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(gmail_mcp, "_now", return_value=NOW)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_only_a_confirmed_capture_is_watched(self):
        src = follow_source()
        for outcome in ("created", "updated", "unchanged", "verified"):
            with self.subTest(outcome=outcome):
                cand = batch_candidate(THREAD_A)
                store = FakeStore({cand["id"]: {"memory": outcome}})
                written = gmail_mcp.record_followup(store, src, cand)
                self.assertEqual(written["thread"], hexid(THREAD_A))
                self.assertEqual(written["at"], int(NOW))
                self.assertEqual(written["source"],
                                 gmail_mcp.cursor_ids(src)["mail"])
        for entry in (
            {"memory": "duplicate_skipped"}, {"memory": "skipped_not_worthy"},
            {"memory": "skipped_extract_failed"}, {"memory": "dry_run"},
            {"memory": "created", "memory_error": "boom"},
            {"memory": "created", "memory_held": True},
            {"memory": "created", "expand_fallback": "stub"},
            {"gmail_mcp": "unreadable"}, None,
        ):
            with self.subTest(entry=entry):
                cand = batch_candidate(THREAD_A)
                store = FakeStore({cand["id"]: entry} if entry else {})
                self.assertIsNone(gmail_mcp.record_followup(store, src, cand))
                self.assertEqual(store.get(cand["id"]), entry)

    def test_a_short_subject_or_bad_thread_is_not_watched(self):
        src = follow_source()
        for cand in (batch_candidate(THREAD_A, subject="Re: ok"),
                     batch_candidate(THREAD_A, subject=None)):
            store = FakeStore({cand["id"]: {"memory": "created"}})
            self.assertIsNone(gmail_mcp.record_followup(store, src, cand))
        cand = batch_candidate(THREAD_A)
        cand["raw"]["thread_id"] = "not-hex"
        store = FakeStore({cand["id"]: {"memory": "created"}})
        self.assertIsNone(gmail_mcp.record_followup(store, src, cand))

    def test_existing_fields_are_kept(self):
        src = follow_source()
        cand = batch_candidate(THREAD_A)
        store = FakeStore({cand["id"]: {
            "memory": "created", "source_id": "gmail:x", "extra": 1}})
        gmail_mcp.record_followup(store, src, cand)
        entry = store.get(cand["id"])
        self.assertEqual((entry["memory"], entry["extra"]), ("created", 1))

    def test_a_dry_run_store_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = state.Store(tmp, dry_run=True)
            cand = batch_candidate(THREAD_A)
            store.entries[cand["id"]] = {"memory": "created"}
            gmail_mcp.record_followup(store, follow_source(), cand)
            self.assertEqual(list(Path(tmp).rglob("*")), [])


class WindowTest(FollowupTestCase):
    def test_followup_days_expiry(self):
        day = 86400
        src = follow_source(followup_days=14)
        for age, searched in ((13 * day, True), (14 * day, True),
                              (14 * day + 1, False), (30 * day, False)):
            with self.subTest(age=age):
                self.world.queries.clear()
                store = store_for(src, THREAD_A, at=int(NOW) - age)
                self.list(src, store)
                self.assertEqual(len(self.world.followup_queries()),
                                 int(searched))

    def test_followup_days_is_configurable(self):
        src = follow_source(followup_days=1)
        store = store_for(src, THREAD_A, at=int(NOW) - 2 * 86400)
        self.list(src, store)
        self.assertEqual(self.world.followup_queries(), [])

    def test_a_later_capture_keeps_the_thread_watched(self):
        src = follow_source(followup_days=14)
        store = FakeStore({
            "gmail:old": dict(watched_entry(src, THREAD_A, at=int(NOW) - 30 * 86400)),
            "gmail:new": dict(watched_entry(src, THREAD_A, at=int(NOW) - 3600)),
        })
        watched, _ = gmail_mcp.watched_threads(src, store, NOW)
        self.assertEqual(watched, [(hexid(THREAD_A), SUBJECT)])

    def test_max_threads_caps_the_searches_most_recent_first(self):
        src = follow_source(followup_max_threads=2)
        store = FakeStore()
        for n, (thread, age) in enumerate(
                ((THREAD_A, 7200), (THREAD_B, 600), (THREAD_C, 3600))):
            store.entries[f"gmail:{hexid(thread)}@{hexid(n)}"] = watched_entry(
                src, thread, subject=f"Subject number {n} here",
                at=int(NOW) - age)
        self.list(src, store)
        self.assertEqual(
            self.world.followup_queries(),
            [f'subject:"Subject number 1 here" after:{AFTER}',
             f'subject:"Subject number 2 here" after:{AFTER}'])
        self.assertIn("watched=3 searched=2 new=0", " ".join(self.lines))

    def test_only_this_sources_threads_are_watched(self):
        src = follow_source()
        other = follow_source(query="label:OTHER_LABEL")
        store = store_for(other, THREAD_A)
        self.list(src, store)
        self.assertEqual(self.world.followup_queries(), [])

    def test_a_failed_capture_entry_is_not_watched(self):
        src = follow_source()
        store = store_for(src, THREAD_A)
        for entry in store.entries.values():
            entry["memory_error"] = "boom"
        self.list(src, store)
        self.assertEqual(self.world.followup_queries(), [])

    def test_garbled_marks_are_ignored(self):
        src = follow_source()
        good = mark(src, THREAD_A)
        store = FakeStore()
        for n, bad in enumerate((
            "text", dict(good, at="yesterday"), dict(good, at=True),
            dict(good, thread="zz"), dict(good, subject=7),
            dict(good, source="other"),
        )):
            store.entries[f"k{n}"] = {
                "memory": "created", gmail_mcp.FOLLOWUP_FIELD: bad}
        self.assertEqual(gmail_mcp.watched_threads(src, store, NOW), ([], []))


class FailureTest(FollowupTestCase):
    def setUp(self):
        super().setUp()
        self.src = follow_source()
        self.store = store_for(self.src, THREAD_A, THREAD_B,
                               subject="Another budget subject")
        self.world.add(M1, THREAD_C, EARLY + 10 * 86400 - 5000, labeled=True)

    def listing(self):
        return self.list(self.src, self.store)

    def test_a_failed_search_is_a_warning_not_an_error(self):
        self.connector.errors = lambda tool, args: "subject:" in args.get("query", "")
        out = self.listing()
        self.assertEqual([c["raw"]["thread_id"] for c in out], [hexid(THREAD_C)])
        warns = [l for l in self.lines if "WARN" in l and "follow-up" in l]
        self.assertEqual(len(warns), 2)
        self.assertIn("searched=0", " ".join(self.lines))

    def test_a_malformed_result_is_a_warning_for_that_thread_only(self):
        store = FakeStore()
        for n, thread in enumerate((THREAD_A, THREAD_B)):
            store.entries[f"gmail:{hexid(thread)}@{hexid(n)}"] = watched_entry(
                self.src, thread, subject=f"Subject number {n} here",
                at=int(NOW) - 600 * (n + 1))
        self.world.add(M3, THREAD_B, int(NOW) - 800,
                       subject="Subject number 1 here")
        real = self.world.search

        def search(args):
            if "Subject number 0 here" in args["query"]:
                return "Quota exceeded"
            return real(args)

        self.connector.search = search
        out = self.list(self.src, store)
        self.assertEqual(
            sorted(c["raw"]["thread_id"] for c in out),
            sorted([hexid(THREAD_B), hexid(THREAD_C)]))
        warns = [l for l in self.lines if "unreadable result" in l]
        self.assertEqual(len(warns), 1)
        self.assertIn(hexid(THREAD_A), warns[0])
        self.assertIn("searched=1", " ".join(self.lines))

    def test_a_session_failure_stops_followups_but_not_the_run(self):
        calls = {"n": 0}
        real = self.connector.__call__

        def flaky(prompt, tools, **kw):
            calls["n"] += 1
            if calls["n"] > 1:  # the main listing is call 1
                raise claude_bridge.BridgeOutage("claude exited")
            return real(prompt, tools, **kw)

        with mock.patch.object(claude_bridge, "call_tools", flaky):
            out = self.listing()
        self.assertEqual([c["raw"]["thread_id"] for c in out], [hexid(THREAD_C)])
        self.assertTrue(any("follow-up searches stopped" in l
                            for l in self.lines))

    def test_the_cursor_is_not_held_by_a_failed_followup(self):
        runtime = {}
        self.connector.errors = lambda tool, args: "subject:" in args.get("query", "")
        self.list(dict(self.src, _gmail_mcp_runtime=runtime), self.store)
        self.assertTrue(runtime["listed"])
        self.assertEqual(runtime["watermarks"], {})

    def test_warnings_name_no_subject_or_query(self):
        self.connector.errors = lambda tool, args: "subject:" in args.get("query", "")
        self.listing()
        self.assertFalse(any("budget" in l for l in self.lines), self.lines)


class DryRunTest(FollowupTestCase):
    def test_dry_run_makes_no_call_and_says_what_it_would_do(self):
        src = follow_source()
        out = self.list(dict(src, _dry_run=True), store_for(src, THREAD_A))
        self.assertEqual(out, [])
        self.assertEqual(self.connector.calls, [])
        self.assertTrue(any("1 follow-up search(es)" in l for l in self.lines))
        self.assertEqual(self.files(), [])

    def test_count_only_searches_and_writes_no_state(self):
        src = follow_source()
        self.world.add(M2, THREAD_A, int(NOW) - 900)
        out = self.list(dict(src, _dry_run=True, _count_only=True),
                        store_for(src, THREAD_A))
        self.assertEqual(len(out), 1)
        self.assertEqual(len(self.world.followup_queries()), 1)
        self.assertEqual(self.files(), [])


class ConfigTest(unittest.TestCase):
    def problems(self, **over):
        with tempfile.TemporaryDirectory() as tmp:
            spec = routine(tmp)
            spec["source"].update(over)
            return config.validate(spec)

    def test_absent_and_valid(self):
        self.assertEqual(self.problems(), [])
        self.assertEqual(self.problems(followups=False), [])
        self.assertEqual(self.problems(followups=True), [])
        self.assertEqual(self.problems(
            followups=True, followup_days=60, followup_max_threads=50,
            followup_query="-from:payroll -subject:foo"), [])
        self.assertEqual(self.problems(
            followups=True, followup_days=1, followup_max_threads=1,
            followup_query='(from:a@example.com OR "two words")'), [])

    def test_flag_must_be_a_bool(self):
        for value in ("yes", 1, None, "true"):
            with self.subTest(value=value):
                problems = self.problems(followups=value)
                self.assertTrue(any("followups must be true or false" in p
                                    for p in problems), problems)

    def test_bounds(self):
        for key, bad in (
            ("followup_days", (0, 61, -1, 1.5, "7", True, None)),
            ("followup_max_threads", (0, 51, -1, 2.5, "3", False, None)),
        ):
            for value in bad:
                with self.subTest(key=key, value=value):
                    problems = self.problems(followups=True, **{key: value})
                    self.assertTrue(any(key in p and "integer from" in p
                                        for p in problems), problems)

    def test_query_rules(self):
        for value in ("", "   ", 5, None, ["a"],
                      "label:x after:2024/01/01", "newer_than:2d foo",
                      "(unbalanced", "unbalanced)", '"open quote',
                      "a\nb", "x" * 501):
            with self.subTest(value=value):
                problems = self.problems(followups=True, followup_query=value)
                self.assertTrue(any("followup_query" in p for p in problems),
                                problems)

    def test_keys_require_followups(self):
        for key, value in (("followup_days", 7), ("followup_max_threads", 3),
                           ("followup_query", "-from:payroll")):
            for extra in ({}, {"followups": False}):
                with self.subTest(key=key, extra=extra):
                    problems = self.problems(**{key: value}, **extra)
                    self.assertTrue(any(f"{key} requires followups: true" in p
                                        for p in problems), problems)

    def test_unknown_key_is_still_refused(self):
        problems = self.problems(followups=True, followup_hours=3)
        self.assertTrue(any("unknown key" in p for p in problems))

    def test_works_with_post_capture(self):
        self.assertEqual(self.problems(
            followups=True, post_capture=["archive"], archive_tool=ARCHIVE,
            post_capture_followups=True), [])


class RunnerFlowTest(unittest.TestCase):
    """runner.run with a World and a mocked memory sink: a label on the first
    message only, then a reply that carries no label."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        (self.base / "state").mkdir()
        self.world = World()
        self.connector = Connector()
        self.connector.search = self.world.search
        self.connector.fetch = self.world.fetch
        self.writes = WriteBridge()
        self.calls = []
        self.items = []
        self.outcomes = ["created", "updated", "updated", "updated"]
        self.lines = []
        self.clock = [NOW]
        stack = [
            mock.patch.object(claude_bridge, "call_tools", self.bridge),
            mock.patch.object(gmail_mcp, "_now", lambda: self.clock[0]),
            mock.patch.object(runner, "utc_now_iso",
                              lambda: gmail_mcp._rfc3339(self.clock[0])),
            mock.patch.object(gmail_mcp, "_sleep", lambda s: None),
            mock.patch.object(gmail_mcp, "log", self.lines.append),
            mock.patch.object(llm, "analyze", lambda r, p: "A summary."),
            mock.patch.object(memory_sink, "capture", self.capture),
            mock.patch.object(runner.person_briefs, "enqueue",
                              lambda *a, **k: None),
            mock.patch.object(runner.person_briefs, "process",
                              lambda *a, **k: None),
        ]
        for patcher in stack:
            patcher.start()
            self.addCleanup(patcher.stop)
        gmail_mcp._last_session[0] = 0.0
        self.world.add(M1, THREAD_A, EARLY, labeled=True)
        self.world.add(M2, THREAD_A, EARLY + 60, labeled=True)

    def bridge(self, prompt, tools, **kw):
        self.calls.append(sorted(tools))
        if SEARCH in tools or FETCH in tools:
            return self.connector(prompt, tools, **kw)
        return self.writes(prompt, tools, **kw)

    def capture(self, routine_, item, summary, dry_run=False):
        self.items.append(item)
        return {"memory": self.outcomes[len(self.items) - 1],
                "memory_entry_id": f"e-{len(self.items)}"}

    def spec(self, **over):
        spec = routine(self.base / "vault")
        spec.pop("output")
        spec["memory"] = {"store": str(self.base / "mem"), "type": "note"}
        spec["source"] = follow_source(**over)
        return spec

    def ledger(self):
        return json.loads((self.base / "state" / "processed.json").read_text())

    def run_spec(self, spec, **kw):
        self.assertEqual(config.validate(spec), [])
        return runner.run(self.base, [spec], **kw)

    def reply(self, mid=M3, minutes=30):
        self.clock[0] = NOW + 3600
        self.world.add(mid, THREAD_A, int(NOW) + minutes * 60,
                       subject="Re: " + SUBJECT)

    def first_run(self, spec):
        self.world.messages[0]["epoch"] = int(NOW) - 4000
        self.world.messages[1]["epoch"] = int(NOW) - 3900
        totals = self.run_spec(spec)
        self.assertEqual((totals["processed"], totals["errors"]), (1, 0))

    def test_without_followups_a_reply_is_never_captured(self):
        spec = self.spec(followups=False)
        self.first_run(spec)
        self.reply()
        totals = self.run_spec(spec)
        self.assertEqual(totals["processed"], 0)
        self.assertEqual(self.world.followup_queries(), [])
        self.assertEqual(len(self.items), 1)
        for entry in self.ledger().values():
            self.assertNotIn(gmail_mcp.FOLLOWUP_FIELD, entry)

    def test_a_reply_updates_the_same_memory_in_place(self):
        spec = self.spec()
        self.first_run(spec)
        first = self.ledger()
        key1 = f"gmail:{hexid(THREAD_A)}@{hexid(M2)}"
        self.assertEqual(list(first), [key1])
        watch = first[key1][gmail_mcp.FOLLOWUP_FIELD]
        self.assertEqual(watch["thread"], hexid(THREAD_A))
        self.assertEqual(watch["subject"], SUBJECT)
        self.assertEqual(watch["at"], int(NOW))
        self.reply()
        totals = self.run_spec(spec)
        self.assertEqual((totals["processed"], totals["errors"]), (1, 0))
        ledger = self.ledger()
        key2 = f"gmail:{hexid(THREAD_A)}@{hexid(M3)}"
        self.assertEqual(sorted(ledger), sorted([key1, key2]))
        self.assertEqual(ledger[key2]["source_id"], f"gmail:{hexid(THREAD_A)}")
        self.assertEqual(
            {memory_sink.source_id_for(i) for i in self.items},
            {f"gmail:{hexid(THREAD_A)}"})
        self.assertEqual(self.items[1]["id"], key2)
        self.assertIn(f"Body of message {hexid(M3)}.", self.items[1]["body"])
        # The watch moves on with the newest capture.
        self.assertEqual(ledger[key2][gmail_mcp.FOLLOWUP_FIELD]["at"],
                         int(NOW) + 3600)
        self.assertTrue(any("followups watched=1 searched=1 new=1" in l
                            for l in self.lines), self.lines)

    def test_the_reply_is_captured_once(self):
        spec = self.spec()
        self.first_run(spec)
        self.reply()
        self.run_spec(spec)
        self.clock[0] += 3600
        totals = self.run_spec(spec)
        self.assertEqual(totals["processed"], 0)
        self.assertEqual(len(self.items), 2)
        self.assertTrue(any("watched=1 searched=1 new=0" in l
                            for l in self.lines), self.lines)

    def test_a_second_reply_is_another_version(self):
        spec = self.spec()
        self.first_run(spec)
        self.reply()
        self.run_spec(spec)
        self.clock[0] = NOW + 7200
        self.world.add(M4, THREAD_A, int(NOW) + 5400, subject="Re: " + SUBJECT)
        totals = self.run_spec(spec)
        self.assertEqual(totals["processed"], 1)
        self.assertEqual(len(self.ledger()), 3)

    def test_the_watch_expires(self):
        spec = self.spec(followup_days=1)
        self.first_run(spec)
        self.clock[0] = NOW + 2 * 86400
        self.world.add(M3, THREAD_A, int(NOW) + 2 * 86400 - 3600,
                       subject="Re: " + SUBJECT)
        totals = self.run_spec(spec)
        self.assertEqual(totals["processed"], 0)
        self.assertEqual(self.world.followup_queries(), [])

    def test_a_failed_followup_search_never_fails_the_run(self):
        spec = self.spec()
        self.first_run(spec)
        self.reply()
        # A new labeled message in another thread: the main listing works.
        self.world.add(M5, THREAD_C, int(NOW) + 600, labeled=True,
                       subject="Another budget subject")
        self.connector.errors = lambda tool, args: "subject:" in args.get("query", "")
        totals = self.run_spec(spec)
        self.assertEqual((totals["processed"], totals["errors"]), (1, 0))
        self.assertTrue(any("WARN" in l and "follow-up" in l
                            for l in self.lines))
        self.assertIn(f"gmail:{hexid(THREAD_C)}@{hexid(M5)}", self.ledger())
        # The cursor moved on; the reply is picked up by the next run
        # (it is inside the overlap window).
        self.connector.errors = lambda tool, args: False
        self.clock[0] += 600
        totals = self.run_spec(spec)
        self.assertEqual((totals["processed"], totals["errors"]), (1, 0))
        self.assertIn(f"gmail:{hexid(THREAD_A)}@{hexid(M3)}", self.ledger())

    def test_dry_run_and_count_only_write_no_state(self):
        spec = self.spec()
        self.first_run(spec)
        self.reply()
        before = (self.base / "state" / "processed.json").read_bytes()
        cursors = (self.base / "state" / "cursors.json").read_bytes()
        self.calls.clear()
        self.run_spec(spec, dry_run=True)
        self.assertEqual(self.calls, [])
        with mock.patch("workspace_daemon.count_only.log", lambda m: None):
            self.run_spec(spec, dry_run=True, count_only=True)
        self.assertEqual(self.calls, [[SEARCH], [SEARCH]])
        self.assertEqual(
            (self.base / "state" / "processed.json").read_bytes(), before)
        self.assertEqual(
            (self.base / "state" / "cursors.json").read_bytes(), cursors)
        self.assertEqual(len(self.items), 1)

    def test_a_followup_capture_is_an_update_for_post_capture(self):
        extra = dict(post_capture=["archive", "unstar"],
                     archive_tool=ARCHIVE, label_tool=LABEL)
        spec = self.spec(**extra)
        self.first_run(spec)
        self.assertEqual(len(self.writes.calls), 1)
        self.reply()
        self.run_spec(spec)
        # Not archived: a later capture needs post_capture_followups.
        self.assertEqual(len(self.writes.calls), 1)
        self.assertTrue(any("follow-up capture" in l for l in self.lines))
        self.clock[0] = NOW + 7200
        self.world.add(M4, THREAD_A, int(NOW) + 5400, subject="Re: " + SUBJECT)
        self.run_spec(self.spec(post_capture_followups=True, **extra))
        self.assertEqual(len(self.writes.calls), 2)
        ids = self.writes.calls[1]["tools"][ARCHIVE]["message_ids"]
        # The overlap window still lists the first reply as well.
        self.assertEqual(ids, [hexid(M3), hexid(M4)])


if __name__ == "__main__":
    unittest.main()
