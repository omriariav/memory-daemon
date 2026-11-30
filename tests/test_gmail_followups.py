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
# The same attack with enough words left to be watched.
HOSTILE = 'x") OR label:inbox ( budget plan'
OVERLAP = 3600
# A watch captured an hour before NOW and never checked starts here.
FAFTER = int(NOW) - 3600 - OVERLAP


def follow_source(**over):
    cfg = source(query=LABEL_QUERY, followups=True, settle_minutes=0)
    cfg.update(over)
    return cfg


def mark(src, thread, subject=SUBJECT, at=None, **extra):
    entry = {
        "thread": hexid(thread), "subject": subject,
        "at": int(NOW) - 3600 if at is None else at,
        "source": gmail_mcp.cursor_ids(src)["mail"],
        "ids": [],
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
        self.writes = 0

    def get(self, key):
        return self.entries.get(key)

    def items(self):
        return list(self.entries.items())

    def record(self, key, entry):
        self.entries[key] = entry

    def record_many(self, entries):
        self.writes += 1
        self.entries.update(entries)


def store_for(src, *threads, **over):
    store = FakeStore()
    for n, thread in enumerate(threads):
        store.entries[f"gmail:{hexid(thread)}@{hexid(n + 100)}"] = (
            watched_entry(src, thread, **over))
    return store


def words(text):
    return re.findall(r"\w+", text.lower())


def contains_words(subject, group):
    """Gmail-like word group: every word of the group is a whole word of the
    subject, in any order, ignoring case and punctuation (never a substring
    of a word). An operator word (OR, AND, AROUND) would not be a word."""
    have, want = set(words(subject)), words(group)
    assert not {"OR", "AND", "AROUND"} & set(group.split()), group
    return bool(want) and all(w in have for w in want)


class World:
    """A scripted mailbox: `search` honours after:, label: and whole-word
    subject:(...) word groups."""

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
        phrase = re.search(r"(?<!-)subject:\(([^)]*)\)", query)
        rows = []
        for m in sorted(self.messages, key=lambda x: -x["epoch"]):
            if m["epoch"] < low:
                continue
            if phrase:
                ok = contains_words(m["subject"], phrase.group(1))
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
            [f'subject:({SUBJECT}) after:{FAFTER}'])
        self.assertEqual(self.world.queries[0], f"({LABEL_QUERY}) after:{AFTER}")

    def test_followup_query_is_anded_in_parens(self):
        src = follow_source(followup_query="-from:payroll -subject:foo")
        self.list(src, store_for(src, THREAD_A))
        self.assertEqual(
            self.world.followup_queries(),
            [f'(-from:payroll -subject:foo) subject:({SUBJECT}) '
             f"after:{FAFTER}"])

    def test_after_is_the_last_check_minus_overlap_not_the_cursor(self):
        src = follow_source(overlap="30m")
        since = gmail_mcp.since_for(src, "2023-11-15T00:00:00Z")
        at, checked = int(NOW) - 86400, int(NOW) - 5000
        store = store_for(src, THREAD_A, at=at, checked_at=checked)
        self.list(dict(src, _since_map={"mail": since}), store)
        (query,) = self.world.followup_queries()
        self.assertEqual(
            int(re.search(r"after:(\d+)", query).group(1)), checked - 1800)
        # Never checked: from the capture.
        self.world.queries.clear()
        store = store_for(src, THREAD_A, at=at)
        self.list(dict(src, _since_map={"mail": since}), store)
        (query,) = self.world.followup_queries()
        self.assertEqual(
            int(re.search(r"after:(\d+)", query).group(1)), at - 1800)

    def test_each_search_is_its_own_session_with_all_arguments_pinned(self):
        src = follow_source()
        store = FakeStore()
        for n, thread in enumerate((THREAD_A, THREAD_B, THREAD_C)):
            store.entries[f"gmail:{hexid(thread)}@{hexid(n)}"] = watched_entry(
                src, thread, subject=f"Subject number {n} here")
        self.list(src, store)
        # the main page, then one session per follow-up search
        self.assertEqual(self.connector.tools_called(), [SEARCH] * 4)
        queries = self.world.followup_queries()
        self.assertEqual(len(queries), 3)
        pins = [a[SEARCH] for a in self.connector.allowlists[1:]]
        self.assertEqual(
            pins, [{"query": q, "max_results": gmail_mcp.SEARCH_LIMIT}
                   for q in queries])

    def test_a_pinned_query_cannot_be_changed_by_the_subject(self):
        src = follow_source()
        store = store_for(src, THREAD_A, subject=HOSTILE)
        self.list(src, store)
        (pin,) = [a[SEARCH] for a in self.connector.allowlists[1:]]
        self.assertEqual(
            pin["query"], f'subject:(x budget plan) after:{FAFTER}')
        self.assertEqual(set(pin), {"query", "max_results"})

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

    def test_a_word_group_matches_any_order_and_case(self):
        src = follow_source()
        self.world.add(M2, THREAD_A, int(NOW) - 900,
                       subject="REVIEW: the budget, quarterly")
        out = self.list(src, store_for(src, THREAD_A))
        self.assertEqual([c["id"] for c in out],
                         [f"gmail:{hexid(THREAD_A)}@{hexid(M2)}"])

    def test_a_subject_with_punctuation_still_finds_its_replies(self):
        # Gmail matched a quoted phrase only with some punctuation kept; the
        # word group does not depend on punctuation at all.
        src = follow_source()
        subject = "Alpha & Beta follow up: GAMMA and next steps"
        store = store_for(src, THREAD_A, subject=subject)
        self.world.add(M2, THREAD_A, int(NOW) - 900, subject="Re: " + subject)
        self.world.add(M3, THREAD_A, int(NOW) - 800, subject="Re: " + subject)
        self.world.add(M4, THREAD_B, int(NOW) - 700, subject="Unrelated news")
        out = self.list(src, store)
        self.assertEqual(out[0]["raw"]["message_ids"], [hexid(M2), hexid(M3)])
        (query,) = self.world.followup_queries()
        self.assertEqual(
            query,
            f"subject:(Alpha Beta follow up GAMMA and next steps) "
            f"after:{FAFTER}")

    def test_a_broader_match_is_dropped_by_the_thread_id_filter(self):
        src = follow_source()
        # Another thread holds every word of the subject, plus more.
        self.world.add(M2, THREAD_B, int(NOW) - 900,
                       subject="Quarterly budget review for the board")
        self.assertEqual(self.list(src, store_for(src, THREAD_A)), [])

    def test_the_fake_mailbox_matches_whole_words_only(self):
        src = follow_source()
        # "Quarterly budget reviews" holds the words, not the whole word.
        self.world.add(M2, THREAD_B, int(NOW) - 900,
                       subject="Quarterly budget reviews")
        self.assertEqual(self.list(src, store_for(src, THREAD_A)), [])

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
            ("Back\\slash subject", None),
            ("Line one\nline\x00two\x1b three", "Line one line two three"),
            ("Zero​width and   sep", "Zero width and sep"),
            ("Reply about Reunion", "Reply about Reunion"),
            # Punctuation and symbols are replaced, never kept.
            ("Q4-budget: don't -label:x", None),
            ("From:me OR to:you {a} [b] <c> ~d * e", "a b c d e"),
            # A word split by punctuation inside is dropped whole, not
            # guessed at as its pieces.
            ("v1.5 release notes", "release notes"),
            ("don't panic now", "panic now"),
            ("Meeting 1:1 notes today", "Meeting notes today"),
            ("Q4-budget review plan", "review plan"),
            ("(draft) [final] {v2}, done!", "draft final v2 done"),
            # More reply, forward and tag prefixes.
            ("AW: WG: SV: VS: Antw: Rif: RE[2]: [EXT] [External] Budget plan",
             "Budget plan"),
            ("Re[12]: Fw: [Project X] Roadmap review", "Roadmap review"),
            ("aw: sv:  VS: Roadmap review", "Roadmap review"),
            ("Awesome roadmap review", "Awesome roadmap review"),
            ("Review: roadmap", "Review roadmap"),
            # Fullwidth operator words are folded and dropped too.
            ("plan \uff2f\uff32 review \uff21\uff2e\uff24 notes",
             "plan review notes"),
            ("plan \uff4f\uff52 review", "plan \uff4f\uff52 review"),
            ("plan \uff21\uff32\uff2f\uff35\uff2e\uff24 review",
             "plan review"),
            (INJECTION, None),
            (HOSTILE, "x budget plan"),
            # Operator words are dropped; lowercase words are just words.
            ("Plan OR budget AND review AROUND 3", "Plan budget review 3"),
            ("this or that and more", "this or that and more"),
            ("Alpha & Beta follow up: GAMMA and next steps",
             "Alpha Beta follow up GAMMA and next steps"),
            ("OR AND AROUND", None), ("OR plan", None),
            ("Only", None), ("a b", None), ("ab cd", "ab cd"),
            ("Launch \N{ROCKET} plan ✅", "Launch plan"),
            # Look-alike quotes are not letters either.
            ("“quoted” words", "quoted words"),
            ("＂hi there＂ now", "hi there now"),
            ("‘single’ «angle» 「corner」",
             "single angle corner"),
            # Letters of other scripts stay.
            ("שלום עולם אחד",
             "שלום עולם אחד"),
            ("Re: Übersicht für März 2026",
             "Übersicht für März 2026"),
            ("Re:", None), ("Re: Fw:", None), ("abc", None),
            ("Re: abc", None), ('"( )"', None), ("", None),
            (None, None), (42, None), ("   ", None),
            ("\N{ROCKET}\N{ROCKET}\N{ROCKET}\N{ROCKET}\N{ROCKET}", None),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(gmail_mcp.normalize_subject(raw), expected)

    def test_length_cap_cuts_at_a_word_boundary(self):
        out = gmail_mcp.normalize_subject("word " * 100)
        self.assertLessEqual(len(out), 120)
        self.assertEqual(set(out.split()), {"word"})
        # 24 words of 4 letters + space: the 25th word would end at 124.
        words_ = [f"w{n:03d}" for n in range(60)]
        out = gmail_mcp.normalize_subject(" ".join(words_))
        self.assertEqual(out.split(), words_[:len(out.split())])
        self.assertLessEqual(len(out), 120)
        self.assertEqual(len(out), 4 * len(out.split()) + len(out.split()) - 1)
        # A word that ends exactly at 120 is kept whole.
        exact = "a" * 115 + " abcd"
        self.assertEqual(gmail_mcp.normalize_subject(exact), exact)
        # A word that would pass 120 is dropped whole, never cut.
        self.assertEqual(
            gmail_mcp.normalize_subject("a" * 100 + " bbbb " + "c" * 50),
            "a" * 100 + " bbbb")
        # Operator words do not count towards the cut.
        out = gmail_mcp.normalize_subject("OR " * 100 + "alpha beta")
        self.assertEqual(out, "alpha beta")

    def test_a_single_word_is_not_watched(self):
        self.assertIsNone(gmail_mcp.normalize_subject("a" * 500))
        self.assertIsNone(gmail_mcp.normalize_subject("Quarterly"))
        self.assertIsNone(gmail_mcp.normalize_subject("Re: Quarterly"))

    def test_short_subjects(self):
        self.assertEqual(gmail_mcp.normalize_subject("Q4 go"), "Q4 go")
        self.assertIsNone(gmail_mcp.normalize_subject("abcd"))
        self.assertIsNone(gmail_mcp.normalize_subject("a b"))

    def test_only_letters_marks_numbers_and_single_spaces_survive(self):
        import unicodedata
        for raw in (HOSTILE, 'a") -label:x ("b more', "{a OR b} (c)",
                    'xyz abc"\\', "ok text\r\n) OR in:anywhere (more",
                    "“foo” ＂bar＂ ″baz″ qux",
                    "café ́ \N{GRINNING FACE} test‮text"):
            with self.subTest(raw=raw):
                out = gmail_mcp.normalize_subject(raw)
                self.assertTrue(out)
                self.assertFalse(
                    {"OR", "AND", "AROUND"} & set(out.split()), out)
                self.assertNotIn(":", out)
                self.assertNotIn("  ", out)
                self.assertEqual(out, out.strip())
                for char in out:
                    self.assertTrue(
                        char == " " or unicodedata.category(char)[0] in "LMN",
                        (raw, char))


class InjectionTest(FollowupTestCase):
    def test_a_hostile_subject_adds_no_operator(self):
        src = follow_source()
        store = store_for(src, THREAD_A, subject=HOSTILE)
        self.list(src, store)
        (query,) = self.world.followup_queries()
        self.assertEqual(
            query, f'subject:(x budget plan) after:{FAFTER}')
        # One word group, no quote, no OR operator, no operator colon but
        # the two the daemon wrote.
        self.assertEqual(query.count('"'), 0)
        self.assertEqual(query.count("("), 1)
        self.assertEqual(query.count(")"), 1)
        self.assertNotIn("OR", query)
        self.assertEqual(query.count(":"), 2)

    def test_lookalike_quotes_cannot_end_the_phrase(self):
        src = follow_source()
        raw = "start ” OR label:inbox “ ＂ more"
        store = store_for(src, THREAD_A, subject=raw)
        self.list(src, store)
        (query,) = self.world.followup_queries()
        self.assertEqual(query.count('"'), 0)
        self.assertEqual(query.count(":"), 2)
        self.assertIn('subject:(start more)', query)

    def test_a_hostile_subject_with_a_followup_query(self):
        src = follow_source(followup_query="-from:payroll")
        self.list(src, store_for(src, THREAD_A, subject=HOSTILE))
        (query,) = self.world.followup_queries()
        self.assertEqual(
            query,
            f'(-from:payroll) subject:(x budget plan) after:{FAFTER}')

    def test_a_hostile_listed_subject_is_stored_normalized(self):
        src = follow_source()
        cand = batch_candidate(THREAD_A, subject=HOSTILE)
        store = FakeStore({cand["id"]: {"memory": "created"}})
        written = gmail_mcp.record_followup(store, src, cand)
        self.assertEqual(written["subject"], "x budget plan")
        self.assertEqual(
            store.get(cand["id"])[gmail_mcp.FOLLOWUP_FIELD], written)

    def test_a_tampered_ledger_subject_is_cleaned_on_read(self):
        src = follow_source()
        store = store_for(
            src, THREAD_A, subject='x"\n) OR in:anywhere ( more words')
        self.list(src, store)
        (query,) = self.world.followup_queries()
        self.assertEqual(
            query, f'subject:(x more words) after:{FAFTER}')

    def test_the_bare_injection_string_is_not_watched_at_all(self):
        src = follow_source()
        self.list(src, store_for(src, THREAD_A, subject=INJECTION))
        self.assertEqual(self.world.followup_queries(), [])
        cand = batch_candidate(THREAD_A, subject=INJECTION)
        store = FakeStore({cand["id"]: {"memory": "created"}})
        self.assertIsNone(gmail_mcp.record_followup(store, src, cand))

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
            "gmail:old": dict(watched_entry(
                src, THREAD_A, at=int(NOW) - 30 * 86400)),
            "gmail:new": dict(watched_entry(src, THREAD_A, at=int(NOW) - 3600)),
        })
        watched, chosen = gmail_mcp.watched_threads(src, store, NOW)
        self.assertEqual(
            [(w["thread"], w["subject"], w["at"], w["key"]) for w in watched],
            [(hexid(THREAD_A), SUBJECT, int(NOW) - 3600, "gmail:new")])
        self.assertEqual(chosen, watched)

    def test_a_future_time_is_read_as_now(self):
        src = follow_source()
        store = store_for(src, THREAD_A, at=int(NOW) + 9 * 86400,
                          checked_at=int(NOW) + 5 * 86400)
        (watch,), _ = gmail_mcp.watched_threads(src, store, NOW)
        self.assertEqual((watch["at"], watch["checked_at"]),
                         (NOW, NOW))
        self.list(src, store)
        (query,) = self.world.followup_queries()
        self.assertEqual(int(re.search(r"after:(\d+)", query).group(1)),
                         int(NOW) - OVERLAP)

    def test_max_threads_caps_the_searches_per_run(self):
        src = follow_source(followup_max_threads=2)
        store = rotation_store(src)
        self.list(src, store)
        self.assertEqual(len(self.world.followup_queries()), 2)
        self.assertIn("watched=3 searched=2 new=0", " ".join(self.lines))

    def test_the_cap_rotates_so_no_thread_is_starved(self):
        src = follow_source(followup_max_threads=2)
        store = rotation_store(src)
        seen = []
        for step in range(3):
            self.world.queries.clear()
            with mock.patch.object(gmail_mcp, "_now",
                                   return_value=NOW + 100 * step):
                gmail_mcp.candidates(dict(
                    src, _processed=store, _gmail_mcp_runtime={}))
            seen.append([re.search(r"subject:\(([^)]*)\)", q).group(1)
                         for q in self.world.followup_queries()])
        # First run: the two most recently captured (all never checked).
        self.assertEqual(seen[0], ["Subject number 1 here",
                                   "Subject number 2 here"])
        # The third thread is never checked, so it goes first next.
        self.assertEqual(seen[1][0], "Subject number 0 here")
        # Within three runs of a cap of two, every thread was searched, and
        # the one left out is the one checked longest ago.
        self.assertEqual({s for run in seen for s in run},
                         {f"Subject number {n} here" for n in range(3)})
        self.assertEqual(seen[2][0], "Subject number 2 here")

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
            dict(good, source="other"), dict(good, at=float("nan")),
        )):
            store.entries[f"k{n}"] = {
                "memory": "created", gmail_mcp.FOLLOWUP_FIELD: bad}
        self.assertEqual(gmail_mcp.watched_threads(src, store, NOW), ([], []))

    def test_a_garbled_checked_at_or_ids_is_read_as_unchecked_or_empty(self):
        src = follow_source()
        store = FakeStore({"k": {"memory": "created",
                                 gmail_mcp.FOLLOWUP_FIELD: mark(
            src, THREAD_A, checked_at="soon", ids="nope")}})
        (watch,), _ = gmail_mcp.watched_threads(src, store, NOW)
        self.assertIsNone(watch["checked_at"])


def rotation_store(src):
    """Three watched threads captured at different times, never checked."""
    store = FakeStore()
    for n, (thread, age) in enumerate(
            ((THREAD_A, 7200), (THREAD_B, 600), (THREAD_C, 3600))):
        store.entries[f"gmail:{hexid(thread)}@{hexid(n)}"] = watched_entry(
            src, thread, subject=f"Subject number {n} here",
            at=int(NOW) - age)
    return store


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

    def test_outage_and_guard_stop_end_followups_and_leave_them_unchecked(self):
        for exc in (claude_bridge.BridgeOutage("sleep"),
                    claude_bridge.BudgetExhausted("budget"),
                    claude_bridge.PausedError("paused")):
            with self.subTest(exc=type(exc).__name__):
                store = rotation_store(self.src)
                calls = {"n": 0}
                real = self.connector.__call__

                def flaky(prompt, tools, **kw):
                    calls["n"] += 1
                    if calls["n"] > 1:
                        raise exc
                    return real(prompt, tools, **kw)

                with mock.patch.object(claude_bridge, "call_tools", flaky):
                    out = self.list(self.src, store)
                self.assertEqual([c["raw"]["thread_id"] for c in out],
                                 [hexid(THREAD_C)])
                self.assertEqual(calls["n"], 2)  # main + the one that failed
                for entry in store.entries.values():
                    self.assertNotIn(
                        "checked_at", entry[gmail_mcp.FOLLOWUP_FIELD])


class CheckedAtTest(FollowupTestCase):
    def watch(self, store, thread=THREAD_A):
        return next(
            e[gmail_mcp.FOLLOWUP_FIELD] for e in store.entries.values()
            if e[gmail_mcp.FOLLOWUP_FIELD]["thread"] == hexid(thread))

    def test_a_usable_search_stamps_checked_at(self):
        src = follow_source()
        store = store_for(src, THREAD_A, THREAD_B)
        self.list(src, store)
        self.assertEqual(self.watch(store)["checked_at"], int(NOW))
        self.assertEqual(self.watch(store, THREAD_B)["checked_at"], int(NOW))
        # The rest of the record is untouched.
        self.assertEqual(self.watch(store)["subject"], SUBJECT)

    def test_a_failed_malformed_or_empty_search_leaves_it_unchecked(self):
        src = follow_source()
        for how in ("error", "garbage", "none"):
            with self.subTest(how=how):
                store = store_for(src, THREAD_A)
                if how == "error":
                    self.connector.errors = lambda t, a: "subject:" in a.get(
                        "query", "")
                elif how == "garbage":
                    self.connector.search = lambda a: (
                        "Quota exceeded" if "subject:" in a["query"]
                        else self.world.search(a))
                else:
                    # The connector answers the main page, then nothing.
                    first = len(self.connector.calls) + 1
                    self.connector.skip = lambda tool, args, n: n > first
                try:
                    self.list(src, store)
                    self.assertNotIn("checked_at", self.watch(store))
                finally:
                    self.connector.skip = lambda tool, args, n: False
                    self.connector.search = self.world.search
                    self.connector.errors = lambda t, a: False

    def test_a_retry_searches_the_same_window(self):
        src = follow_source()
        store = store_for(src, THREAD_A)
        self.connector.errors = lambda t, a: "subject:" in a.get("query", "")
        self.list(src, store)
        self.connector.errors = lambda t, a: False
        self.world.queries.clear()
        with mock.patch.object(gmail_mcp, "_now",
                               return_value=NOW + 30 * 3600):
            self.list(src, store)
        # Thirty hours on, the retry still starts at the capture - overlap.
        (query,) = self.world.followup_queries()
        self.assertEqual(query, f'subject:({SUBJECT}) after:{FAFTER}')

    def test_a_reply_waiting_for_capture_leaves_it_unchecked(self):
        src = follow_source()
        store = store_for(src, THREAD_A)
        self.world.add(M2, THREAD_A, int(NOW) - 900, subject="Re: " + SUBJECT)
        out = self.list(src, store)
        self.assertEqual(len(out), 1)
        # The capture has not happened: a failure there is searched again.
        self.assertNotIn("checked_at", self.watch(store))
        # Once it is ledgered the thread is checked as usual.
        store.entries[out[0]["id"]] = {"memory": "updated"}
        self.list(src, store)
        self.assertEqual(self.watch(store)["checked_at"], int(NOW))

    def test_a_settling_reply_is_searched_again(self):
        src = follow_source(settle_minutes=30)
        store = store_for(src, THREAD_A)
        self.world.add(M2, THREAD_A, int(NOW) - 60, subject="Re: " + SUBJECT)
        out = self.list(src, store)
        self.assertTrue(out[0]["raw"]["_deferred"])
        self.assertNotIn("checked_at", self.watch(store))

    def test_a_second_page_with_none_of_the_thread_is_not_a_check(self):
        src = follow_source()
        page = search_text([{"mid": M3, "thread": THREAD_B, "epoch": int(NOW) - 5,
                             "subject": SUBJECT}], token="NEXT")
        self.connector.search = lambda a: (
            page if "subject:" in a["query"] else search_text([]))
        store = store_for(src, THREAD_A)
        self.list(src, store)
        self.assertNotIn("checked_at", self.watch(store))
        warns = [l for l in self.lines if "more than one page" in l]
        self.assertEqual(len(warns), 1)
        self.assertIn(hexid(THREAD_A), warns[0])
        self.assertNotIn(SUBJECT, warns[0])

    def test_a_second_page_with_hits_of_the_thread_proceeds(self):
        src = follow_source()
        page = search_text([{"mid": M2, "thread": THREAD_A, "epoch": int(NOW) - 900,
                             "subject": SUBJECT}], token="NEXT")
        self.connector.search = lambda a: (
            page if "subject:" in a["query"] else search_text([]))
        store = store_for(src, THREAD_A)
        out = self.list(src, store)
        self.assertEqual(out[0]["id"], f"gmail:{hexid(THREAD_A)}@{hexid(M2)}")
        self.assertTrue(any("more than one page" in l for l in self.lines))
        self.assertIn("searched=1", " ".join(self.lines))


class MonotonicTest(FollowupTestCase):
    """A group whose newest message is already part of a captured version is
    never captured again as a new version."""

    def ledger_with_reply_captured(self, src):
        store = FakeStore()
        store.entries[f"gmail:{hexid(THREAD_A)}@{hexid(M2)}"] = dict(
            watched_entry(src, THREAD_A), memory="updated",
            source_id=f"gmail:{hexid(THREAD_A)}")
        store.entries[f"gmail:{hexid(THREAD_A)}@{hexid(M2)}"][
            gmail_mcp.FOLLOWUP_FIELD]["ids"] = [hexid(M1), hexid(M2)]
        return store

    def test_an_older_version_is_not_captured_over_a_newer_one(self):
        src = follow_source()
        store = self.ledger_with_reply_captured(src)
        # Only the old labeled message is listed again (no T@M1 ledger key).
        self.world.add(M1, THREAD_A, int(NOW) - 600, labeled=True)
        out = gmail_mcp.candidates(dict(src, _processed=store))
        self.assertEqual(out, [])
        self.assertNotIn("stale", " ".join(self.lines))

    def test_a_newer_message_is_still_captured(self):
        src = follow_source()
        store = self.ledger_with_reply_captured(src)
        self.world.add(M3, THREAD_A, int(NOW) - 600, subject="Re: " + SUBJECT)
        out = gmail_mcp.candidates(dict(src, _processed=store))
        self.assertEqual([c["id"] for c in out],
                         [f"gmail:{hexid(THREAD_A)}@{hexid(M3)}"])

    def test_a_thread_without_a_watch_is_unchanged(self):
        src = follow_source()
        self.world.add(M1, THREAD_B, int(NOW) - 600, labeled=True)
        out = gmail_mcp.candidates(dict(src, _processed=FakeStore()))
        self.assertEqual(len(out), 1)

    def test_behaviour_is_unchanged_when_followups_is_off(self):
        src = follow_source(followups=False)
        store = self.ledger_with_reply_captured(follow_source())
        self.world.add(M1, THREAD_A, int(NOW) - 600, labeled=True)
        out = gmail_mcp.candidates(dict(src, _processed=store))
        self.assertEqual([c["id"] for c in out],
                         [f"gmail:{hexid(THREAD_A)}@{hexid(M1)}"])

    def test_ids_of_a_failed_version_do_not_count(self):
        src = follow_source()
        store = self.ledger_with_reply_captured(src)
        for entry in store.entries.values():
            entry["memory_error"] = "boom"
        self.world.add(M1, THREAD_A, int(NOW) - 600, labeled=True)
        out = gmail_mcp.candidates(dict(src, _processed=store))
        self.assertEqual(len(out), 1)

    def test_record_followup_keeps_the_message_ids_that_were_read(self):
        src = follow_source()
        cand = batch_candidate(THREAD_A, newest=M2)
        cand["raw"]["fetch_ids"] = [hexid(M1), hexid(M2), "zz"]
        store = FakeStore({cand["id"]: {"memory": "created"}})
        with mock.patch.object(gmail_mcp, "_now", return_value=NOW):
            written = gmail_mcp.record_followup(store, src, cand)
        # A malformed id list is dropped whole, never partly trusted.
        self.assertEqual(written["ids"], [])
        cand["raw"]["fetch_ids"] = [hexid(M1), hexid(M2), hexid(M2)]
        with mock.patch.object(gmail_mcp, "_now", return_value=NOW):
            written = gmail_mcp.record_followup(store, src, cand)
        self.assertEqual(written["ids"], [hexid(M1), hexid(M2)])

    def test_a_listed_but_unread_id_is_not_marked_captured(self):
        src = follow_source()
        cand = batch_candidate(THREAD_A, newest=M3)
        cand["raw"]["message_ids"] = [hexid(M1), hexid(M2), hexid(M3)]
        cand["raw"]["fetch_ids"] = [hexid(M3)]
        store = FakeStore({cand["id"]: {"memory": "unchanged"}})
        with mock.patch.object(gmail_mcp, "_now", return_value=NOW):
            written = gmail_mcp.record_followup(store, src, cand)
        self.assertEqual(written["ids"], [hexid(M3)])

    def test_the_unread_message_is_a_new_version_next_time(self):
        src = follow_source()
        cand = batch_candidate(THREAD_A, newest=M3)
        cand["raw"]["fetch_ids"] = [hexid(M3)]
        store = FakeStore({cand["id"]: {"memory": "created"}})
        with mock.patch.object(gmail_mcp, "_now", return_value=NOW):
            gmail_mcp.record_followup(store, src, cand)
        self.world.add(M2, THREAD_A, int(NOW) - 900, subject="Re: " + SUBJECT)
        self.world.add(M3, THREAD_A, int(NOW) - 800, subject="Re: " + SUBJECT)
        out = gmail_mcp.candidates(dict(src, _processed=store))
        # M2 was only listed before, never read: it is captured now.
        self.assertEqual([c["id"] for c in out],
                         [f"gmail:{hexid(THREAD_A)}@{hexid(M2)}"])


class FetchPlanTest(FollowupTestCase):
    """The version message is always read, however its Date sorts."""

    def captured(self, src, ids):
        store = FakeStore()
        entry = dict(
            watched_entry(src, THREAD_A), memory="updated",
            source_id=f"gmail:{hexid(THREAD_A)}")
        entry[gmail_mcp.FOLLOWUP_FIELD]["ids"] = [hexid(i) for i in ids]
        store.entries[f"gmail:{hexid(THREAD_A)}@{hexid(ids[-1])}"] = entry
        return store

    def test_read_thread_off_reads_exactly_the_skewed_reply(self):
        src = follow_source(read_thread=False)
        store = self.captured(src, [M1, M2])
        self.world.add(M2, THREAD_A, int(NOW) - 900)   # captured, newest date
        self.world.add(M3, THREAD_A, int(NOW) - 1500)  # skewed reply
        (cand,) = self.list(src, store)
        self.assertEqual(cand["id"], f"gmail:{hexid(THREAD_A)}@{hexid(M3)}")
        self.assertEqual(cand["raw"]["fetch_ids"], [hexid(M3)])

    def test_read_thread_on_keeps_the_version_in_a_long_group(self):
        src = follow_source(max_messages_per_thread=2)
        store = self.captured(src, [M1, M2])
        self.world.add(M1, THREAD_A, int(NOW) - 3000)
        self.world.add(M2, THREAD_A, int(NOW) - 900)
        self.world.add(M4, THREAD_A, int(NOW) - 800)
        self.world.add(M5, THREAD_A, int(NOW) - 700)
        # The reply that is new, but dated before M4 and M5.
        self.world.add(M3, THREAD_A, int(NOW) - 2000)
        store.entries[next(iter(store.entries))][
            gmail_mcp.FOLLOWUP_FIELD]["ids"] += [hexid(M4), hexid(M5)]
        (cand,) = self.list(src, store)
        plan = cand["raw"]["fetch_ids"]
        self.assertEqual(cand["id"], f"gmail:{hexid(THREAD_A)}@{hexid(M3)}")
        self.assertIn(hexid(M3), plan)
        self.assertEqual(plan[-1], hexid(M3))  # the version is read last
        self.assertEqual(len(plan), 2)
        # The oldest of the newest-by-Date two was given up for it.
        self.assertEqual(plan, [hexid(M5), hexid(M3)])

    def test_the_plan_is_unchanged_for_an_ordinary_group(self):
        src = follow_source(max_messages_per_thread=3)
        for n, mid in enumerate((M1, M2, M3, M4)):
            self.world.add(mid, THREAD_A, int(NOW) - 5000 + 100 * n,
                           labeled=True)
        (cand,) = gmail_mcp.candidates(dict(
            src, followups=False, _processed=FakeStore()))
        self.assertEqual(cand["raw"]["fetch_ids"],
                         [hexid(M2), hexid(M3), hexid(M4)])
        src = follow_source(read_thread=False)
        (cand,) = gmail_mcp.candidates(dict(src, _processed=FakeStore()))
        self.assertEqual(cand["raw"]["fetch_ids"], [hexid(M4)])

    def test_a_dropped_group_still_prunes_old_read_attempts(self):
        src = follow_source()
        store = self.captured(src, [M1, M2])
        self.world.add(M1, THREAD_A, int(NOW) - 600, labeled=True)
        self.world.add(M2, THREAD_A, int(NOW) - 900, labeled=True)
        gmail_mcp._save_attempts({
            f"gmail:{hexid(THREAD_A)}@{hexid(M5)}": {"n": 1, "lone": 0, "at": 1},
            f"gmail:{hexid(THREAD_B)}@{hexid(M5)}": {"n": 1, "lone": 0, "at": 1},
        })
        self.assertEqual(gmail_mcp.candidates(dict(src, _processed=store)), [])
        left = gmail_mcp._load_attempts()
        # The captured thread's other versions go; an unrelated thread stays.
        self.assertEqual(list(left), [f"gmail:{hexid(THREAD_B)}@{hexid(M5)}"])


class BackfillTest(FollowupTestCase):
    def setUp(self):
        super().setUp()
        self.src = follow_source(followup_days=14)
        self.stamp = gmail_mcp._rfc3339(int(NOW) - 3 * 86400)
        self.stamp_epoch = int(gmail_mcp.slack_source._rfc3339_epoch(self.stamp))

    def captured_store(self, memory="created", **extra):
        store = FakeStore()
        store.entries[f"gmail:{hexid(THREAD_A)}@{hexid(M2)}"] = dict(
            {"rule_id": RID, "source_kind": "gmail_mcp",
             "source_id": f"gmail:{hexid(THREAD_A)}", "memory": memory,
             "processed_at": self.stamp}, **extra)
        return store

    def labeled(self):
        self.world.add(M1, THREAD_A, int(NOW) - 86400, labeled=True,
                       subject=SUBJECT)
        self.world.add(M2, THREAD_A, int(NOW) - 80000, labeled=True,
                       subject="Re: " + SUBJECT)
        self.world.add(M3, THREAD_B, int(NOW) - 70000, labeled=True,
                       subject="Another budget subject")

    def test_records_watches_for_captured_threads_only(self):
        self.labeled()
        store = self.captured_store()
        counts = gmail_mcp.backfill_followups(self.src, store)
        self.assertEqual(counts, {"threads": 2, "captured": 1, "watched": 0,
                                  "recorded": 1, "unwatchable": 0,
                                  "skipped_expired": 0})
        (entry,) = store.entries.values()
        watch = entry[gmail_mcp.FOLLOWUP_FIELD]
        self.assertEqual(watch["thread"], hexid(THREAD_A))
        self.assertEqual(watch["subject"], SUBJECT)
        self.assertEqual(watch["at"], self.stamp_epoch)
        self.assertEqual(watch["source"], gmail_mcp.cursor_ids(self.src)["mail"])
        self.assertEqual(watch["ids"], [hexid(M1), hexid(M2)])
        self.assertNotIn("checked_at", watch)
        self.assertEqual(entry["memory"], "created")  # nothing else changed

    def test_searches_only_and_no_fetch(self):
        self.labeled()
        gmail_mcp.backfill_followups(self.src, self.captured_store())
        self.assertEqual(set(self.connector.tools_called()), {SEARCH})
        (query,) = self.world.queries
        self.assertEqual(
            query, f"({LABEL_QUERY}) after:{int(NOW) - 14 * 86400}")

    def test_a_dry_run_counts_and_writes_nothing(self):
        self.labeled()
        store = self.captured_store()
        before = json.dumps(store.entries, sort_keys=True)
        counts = gmail_mcp.backfill_followups(self.src, store, dry_run=True)
        self.assertEqual(counts["recorded"], 1)
        self.assertEqual(json.dumps(store.entries, sort_keys=True), before)
        self.assertEqual(self.files(), [])

    def test_the_other_ledger_outcomes_are_not_watched(self):
        self.labeled()
        for extra in ({"memory": "duplicate_skipped"},
                      {"memory": "skipped_not_worthy"},
                      {"memory_error": "boom"}, {"memory_held": True}):
            with self.subTest(extra=extra):
                store = self.captured_store(**extra) if "memory" not in extra \
                    else self.captured_store(extra["memory"])
                counts = gmail_mcp.backfill_followups(self.src, store)
                self.assertEqual(counts["recorded"], 0)

    def test_a_thread_that_is_already_watched_is_left_alone(self):
        self.labeled()
        store = self.captured_store()
        gmail_mcp.backfill_followups(self.src, store)
        before = json.dumps(store.entries, sort_keys=True)
        counts = gmail_mcp.backfill_followups(self.src, store)
        self.assertEqual((counts["watched"], counts["recorded"]), (1, 0))
        self.assertEqual(json.dumps(store.entries, sort_keys=True), before)

    def test_an_unwatchable_subject_or_stamp_is_counted(self):
        self.world.add(M2, THREAD_A, int(NOW) - 80000, labeled=True,
                       subject="Re: ok")
        counts = gmail_mcp.backfill_followups(self.src, self.captured_store())
        self.assertEqual((counts["recorded"], counts["unwatchable"]), (0, 1))
        self.world.messages.clear()
        self.world.add(M2, THREAD_A, int(NOW) - 80000, labeled=True)
        store = self.captured_store(processed_at="not a time")
        counts = gmail_mcp.backfill_followups(self.src, store)
        self.assertEqual((counts["recorded"], counts["unwatchable"]), (0, 1))

    def test_an_entry_older_than_the_watch_window_is_skipped(self):
        self.labeled()
        old = gmail_mcp._rfc3339(int(NOW) - 20 * 86400)
        store = self.captured_store(processed_at=old)
        before = json.dumps(store.entries, sort_keys=True)
        counts = gmail_mcp.backfill_followups(self.src, store)
        self.assertEqual((counts["recorded"], counts["skipped_expired"]),
                         (0, 1))
        self.assertEqual(json.dumps(store.entries, sort_keys=True), before)
        # Exactly at the edge it still counts.
        edge = gmail_mcp._rfc3339(int(NOW) - 14 * 86400)
        counts = gmail_mcp.backfill_followups(
            self.src, self.captured_store(processed_at=edge))
        self.assertEqual(counts["recorded"], 1)

    def test_all_watches_are_written_in_one_ledger_write(self):
        self.labeled()
        store = self.captured_store()
        store.entries[f"gmail:{hexid(THREAD_B)}@{hexid(M3)}"] = dict(
            next(iter(store.entries.values())),
            source_id=f"gmail:{hexid(THREAD_B)}")
        counts = gmail_mcp.backfill_followups(self.src, store)
        self.assertEqual(counts["recorded"], 2)
        self.assertEqual(store.writes, 1)

    def test_a_future_processed_at_is_read_as_now(self):
        self.labeled()
        store = self.captured_store(processed_at="2099-01-01T00:00:00Z")
        gmail_mcp.backfill_followups(self.src, store)
        (entry,) = store.entries.values()
        self.assertEqual(entry[gmail_mcp.FOLLOWUP_FIELD]["at"], int(NOW))

    def test_needs_followups(self):
        with self.assertRaises(gmail_mcp.GmailMcpError):
            gmail_mcp.backfill_followups(
                follow_source(followups=False), FakeStore())

    def test_the_backfilled_watch_is_searched_next_run(self):
        self.labeled()
        store = self.captured_store()
        gmail_mcp.backfill_followups(self.src, store)
        self.world.add(M4, THREAD_A, int(NOW) - 900, subject="Re: " + SUBJECT)
        self.world.queries.clear()
        out = gmail_mcp.candidates(dict(self.src, _processed=store))
        self.assertIn(f"gmail:{hexid(THREAD_A)}@{hexid(M4)}",
                      [c["id"] for c in out])


class BackfillCliTest(FollowupTestCase):
    def setUp(self):
        super().setUp()
        import daemon
        self.daemon = daemon
        self.base = Path(self.tmp.name)
        (self.base / "state").mkdir()
        self.spec = routine(self.base / "vault")
        self.spec["source"] = follow_source()
        self.spec["source"]["followup_days"] = 14
        for patcher in (
            mock.patch("daemon.BASE_DIR", self.base),
            mock.patch("daemon.set_log_file", lambda path: None),
            mock.patch("daemon.config.discover", lambda base: [self.spec]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.world.add(M2, THREAD_A, int(NOW) - 80000, labeled=True)
        ledger = {f"gmail:{hexid(THREAD_A)}@{hexid(M2)}": {
            "rule_id": RID, "source_kind": "gmail_mcp", "memory": "created",
            "source_id": f"gmail:{hexid(THREAD_A)}",
            "processed_at": gmail_mcp._rfc3339(int(NOW) - 3 * 86400)}}
        (self.base / "state" / "processed.json").write_text(json.dumps(ledger))

    def args(self, **over):
        from types import SimpleNamespace
        base = dict(routine=RID, dry_run=False, ignore_pause=False)
        base.update(over)
        return SimpleNamespace(**base)

    def ledger(self):
        return json.loads((self.base / "state" / "processed.json").read_text())

    def test_dry_run_prints_counts_only_and_writes_nothing(self):
        import contextlib
        import io
        before = (self.base / "state" / "processed.json").read_bytes()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.daemon.cmd_gmail_followups_backfill(
                self.args(dry_run=True))
        self.assertEqual(code, 0)
        self.assertIn("would record 1 watch(es)", out.getvalue())
        self.assertNotIn(SUBJECT, out.getvalue())
        self.assertEqual(
            (self.base / "state" / "processed.json").read_bytes(), before)

    def test_records_the_watch(self):
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = self.daemon.cmd_gmail_followups_backfill(self.args())
        self.assertEqual(code, 0)
        self.assertIn("recorded 1 watch(es)", out.getvalue())
        (entry,) = self.ledger().values()
        self.assertEqual(entry[gmail_mcp.FOLLOWUP_FIELD]["subject"], SUBJECT)
        self.assertEqual(entry["memory"], "created")

    def test_a_routine_without_followups_is_refused(self):
        import contextlib
        import io
        self.spec["source"]["followups"] = False
        self.spec["source"].pop("followup_days")
        with contextlib.redirect_stderr(io.StringIO()):
            code = self.daemon.cmd_gmail_followups_backfill(self.args())
        self.assertEqual(code, 1)

    def test_a_busy_run_lock_refuses_the_write(self):
        import contextlib
        import io
        real = state.RunLock
        before = (self.base / "state" / "processed.json").read_bytes()
        with real(self.base, name="run"), mock.patch.object(
                state, "RunLock",
                lambda base, name="run", wait=0: real(base, name=name, wait=0)):
            with contextlib.redirect_stderr(io.StringIO()):
                code = self.daemon.cmd_gmail_followups_backfill(self.args())
        self.assertEqual(code, 1)
        self.assertEqual(
            (self.base / "state" / "processed.json").read_bytes(), before)

    def guarded_bridge(self, seen):
        """The connector, behind the real pause and budget guards."""
        real = self.connector

        def call(prompt, tools, **kw):
            seen.append((claude_bridge.current_tag(),
                         claude_bridge._IGNORE_PAUSE.get(),
                         claude_bridge._USAGE_SCOPE.get().cap))
            claude_bridge._check_guards(self.base)
            return real(prompt, tools, **kw)

        return mock.patch.object(claude_bridge, "call_tools", call)

    def test_ignore_pause_lets_the_bridge_calls_through(self):
        import contextlib
        import io
        (self.base / "state" / "PAUSED").write_text("maintenance\n")
        seen = []
        with self.guarded_bridge(seen), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            # Paused and no flag: nothing runs.
            self.assertEqual(
                self.daemon.cmd_gmail_followups_backfill(self.args()), 0)
            self.assertEqual(seen, [])
            code = self.daemon.cmd_gmail_followups_backfill(
                self.args(ignore_pause=True))
        self.assertEqual(code, 0)
        self.assertIn("recorded 1 watch(es)", out.getvalue())
        self.assertTrue(seen)
        self.assertTrue(all(ignore for _tag, ignore, _cap in seen))

    def test_the_bridge_calls_are_charged_to_the_routine_and_its_cap(self):
        import contextlib
        import io
        self.spec["budget"] = {"daily_usd": 1.5}
        seen = []
        with self.guarded_bridge(seen), \
                contextlib.redirect_stdout(io.StringIO()):
            self.daemon.cmd_gmail_followups_backfill(self.args(dry_run=True))
        self.assertTrue(seen)
        self.assertEqual({(tag, cap) for tag, _i, cap in seen},
                         {(RID, 1.5)})

    def test_a_routine_over_its_daily_cap_is_held(self):
        import contextlib
        import io
        self.spec["budget"] = {"daily_usd": 1.5}
        before = (self.base / "state" / "processed.json").read_bytes()
        seen = []
        with self.guarded_bridge(seen), mock.patch.object(
                claude_bridge, "budget_hold",
                lambda base, routine=None, cap=None, *a, **k: (
                    ("routine", "routine budget used") if cap else None)):
            with contextlib.redirect_stdout(io.StringIO()):
                code = self.daemon.cmd_gmail_followups_backfill(self.args())
        self.assertEqual(code, 1)
        self.assertEqual(
            (self.base / "state" / "processed.json").read_bytes(), before)

    def test_the_parser_knows_the_command(self):
        import subprocess
        import sys
        out = subprocess.run(
            [sys.executable, str(Path(self.daemon.__file__)),
             "gmail-followups-backfill", "--help"],
            capture_output=True, text=True, check=True).stdout
        self.assertIn("--dry-run", out)


class ClockSkewTest(FollowupTestCase):
    """A reply whose Date header is older than a captured message (or was
    clamped to the window floor) is a new version of its own."""

    def captured(self, src):
        store = FakeStore()
        entry = dict(
            watched_entry(src, THREAD_A), memory="updated",
            source_id=f"gmail:{hexid(THREAD_A)}")
        entry[gmail_mcp.FOLLOWUP_FIELD]["ids"] = [hexid(M1), hexid(M2)]
        store.entries[f"gmail:{hexid(THREAD_A)}@{hexid(M2)}"] = entry
        return store

    def watch(self, store):
        return next(iter(store.entries.values()))[gmail_mcp.FOLLOWUP_FIELD]

    def test_an_older_dated_reply_still_makes_a_candidate(self):
        src = follow_source()
        store = self.captured(src)
        self.world.add(M2, THREAD_A, int(NOW) - 900, subject="Re: " + SUBJECT)
        # Newer in the mailbox, but its Date header says it is older.
        self.world.add(M3, THREAD_A, int(NOW) - 1500, subject="Re: " + SUBJECT)
        out = self.list(src, store)
        self.assertEqual([c["id"] for c in out],
                         [f"gmail:{hexid(THREAD_A)}@{hexid(M3)}"])
        self.assertEqual(out[0]["raw"]["newest_message_id"], hexid(M3))
        # Searched, but not checked until that capture is in the ledger.
        self.assertEqual(self.watch(store)["attempted_at"], int(NOW))
        self.assertNotIn("checked_at", self.watch(store))
        self.assertIn("new=1", " ".join(self.lines))

    def test_checked_once_the_skewed_reply_is_captured(self):
        src = follow_source()
        store = self.captured(src)
        self.world.add(M2, THREAD_A, int(NOW) - 900)
        self.world.add(M3, THREAD_A, int(NOW) - 1500)
        out = self.list(src, store)
        store.entries[out[0]["id"]] = dict(
            watched_entry(src, THREAD_A), memory="updated")
        store.entries[out[0]["id"]][gmail_mcp.FOLLOWUP_FIELD]["ids"] = [
            hexid(M1), hexid(M2), hexid(M3)]
        self.world.queries.clear()
        self.assertEqual(self.list(src, store), [])
        self.assertEqual(
            store.entries[out[0]["id"]][gmail_mcp.FOLLOWUP_FIELD][
                "checked_at"], int(NOW))

    def test_a_reply_clamped_to_the_window_floor_is_not_lost(self):
        src = follow_source()
        store = self.captured(src)
        self.world.add(M2, THREAD_A, int(NOW) - 900)
        # A Date header from long ago, clamped up to the search start.
        self.world.add(M3, THREAD_A, FAFTER + 5)
        self.world.messages[-1]["epoch"] = FAFTER + 5
        out = self.list(src, store)
        self.assertEqual([c["id"] for c in out],
                         [f"gmail:{hexid(THREAD_A)}@{hexid(M3)}"])

    def test_the_version_is_the_newest_uncaptured_message(self):
        src = follow_source()
        store = self.captured(src)
        self.world.add(M2, THREAD_A, int(NOW) - 100)  # captured, newest
        self.world.add(M3, THREAD_A, int(NOW) - 900)
        self.world.add(M4, THREAD_A, int(NOW) - 800)
        out = self.list(src, store)
        self.assertEqual(out[0]["id"], f"gmail:{hexid(THREAD_A)}@{hexid(M4)}")
        self.assertEqual(out[0]["raw"]["newest_ts"], int(NOW) - 800)

    def test_the_tie_between_uncaptured_messages_is_by_id(self):
        src = follow_source()
        store = self.captured(src)
        self.world.add(M2, THREAD_A, int(NOW) - 100)
        self.world.add(M4, THREAD_A, int(NOW) - 900)
        self.world.add(M3, THREAD_A, int(NOW) - 900)
        out = self.list(src, store)
        self.assertEqual(out[0]["id"], f"gmail:{hexid(THREAD_A)}@{hexid(M4)}")

    def test_an_already_captured_group_alone_is_still_not_captured(self):
        src = follow_source()
        store = self.captured(src)
        self.world.add(M1, THREAD_A, int(NOW) - 600, labeled=True)
        self.world.add(M2, THREAD_A, int(NOW) - 900)
        self.assertEqual(
            gmail_mcp.candidates(dict(src, _processed=store)), [])
        self.assertNotIn("stale", " ".join(self.lines))


class RotationTest(FollowupTestCase):
    """A thread whose search keeps failing cannot hold a slot forever."""

    def two_threads(self, src):
        store = FakeStore()
        for n, (thread, age) in enumerate(((THREAD_A, 600), (THREAD_B, 3000))):
            store.entries[f"gmail:{hexid(thread)}@{hexid(n)}"] = watched_entry(
                src, thread, subject=f"Subject number {n} here",
                at=int(NOW) - age)
        return store

    def subjects(self):
        # A failed call is issued once more in a fresh session: de-duplicate.
        return list(dict.fromkeys(
            re.search(r"subject:\(([^)]*)\)", q).group(1)
            for q in self.world.followup_queries()))

    def watch(self, store, thread):
        return next(e[gmail_mcp.FOLLOWUP_FIELD] for e in store.entries.values()
                    if e[gmail_mcp.FOLLOWUP_FIELD]["thread"] == hexid(thread))

    def test_a_failing_thread_gives_way_to_a_healthy_one(self):
        src = follow_source(followup_max_threads=1)
        store = self.two_threads(src)
        self.connector.errors = lambda t, a: (
            "Subject number 0 here" in a.get("query", ""))
        runs = []
        for step in range(3):
            self.world.queries.clear()
            with mock.patch.object(gmail_mcp, "_now",
                                   return_value=NOW + 10 * step):
                gmail_mcp.candidates(dict(src, _processed=store))
            runs.append(self.subjects())
        # The newer capture (the failing one) goes first, then the healthy
        # one, then the one tried longest ago: the failing one again.
        self.assertEqual(runs, [["Subject number 0 here"],
                                ["Subject number 1 here"],
                                ["Subject number 0 here"]])
        failing = self.watch(store, THREAD_A)
        self.assertNotIn("checked_at", failing)  # still retried from capture
        self.assertEqual(self.watch(store, THREAD_B)["checked_at"],
                         int(NOW) + 10)

    def test_a_thread_with_nothing_of_its_own_on_page_one_rotates_too(self):
        src = follow_source(followup_max_threads=1)
        store = self.two_threads(src)
        page = search_text([{"mid": M3, "thread": THREAD_C,
                             "epoch": int(NOW) - 5,
                             "subject": "Subject number 0 here"}],
                           token="NEXT")
        real = self.world.search
        def search(args):
            if "Subject number 0 here" in args["query"]:
                self.world.queries.append(args["query"])
                return page
            return real(args)

        self.connector.search = search
        runs = []
        for step in range(2):
            self.world.queries.clear()
            with mock.patch.object(gmail_mcp, "_now",
                                   return_value=NOW + 10 * step):
                gmail_mcp.candidates(dict(src, _processed=store))
            runs.append(self.subjects())
        self.assertEqual(runs, [["Subject number 0 here"],
                                ["Subject number 1 here"]])
        self.assertNotIn("checked_at", self.watch(store, THREAD_A))
        self.assertEqual(self.watch(store, THREAD_A)["attempted_at"], int(NOW))

    def test_an_unattempted_thread_goes_before_an_attempted_one(self):
        src = follow_source(followup_max_threads=1)
        store = self.two_threads(src)
        entry = next(iter(store.entries.values()))
        entry[gmail_mcp.FOLLOWUP_FIELD]["attempted_at"] = int(NOW) - 10
        _, chosen = gmail_mcp.watched_threads(src, store, NOW)
        self.assertEqual([w["thread"] for w in chosen], [hexid(THREAD_B)])

    def test_the_rotation_follows_attempts_not_checks(self):
        src = follow_source(followup_max_threads=1)
        store = self.two_threads(src)
        for n, entry in enumerate(store.entries.values()):
            mark = entry[gmail_mcp.FOLLOWUP_FIELD]
            mark["checked_at"] = int(NOW) - 5000  # checked long ago
            mark["attempted_at"] = int(NOW) - 100 * (n + 1)
        _, chosen = gmail_mcp.watched_threads(src, store, NOW)
        # The second was attempted longest ago.
        self.assertEqual([w["thread"] for w in chosen], [hexid(THREAD_B)])

    def test_every_thread_searched_is_stamped_in_one_write(self):
        src = follow_source(followup_max_threads=5)
        store = store_for(src, THREAD_A, THREAD_B, THREAD_C)
        for n, entry in enumerate(store.entries.values()):
            entry[gmail_mcp.FOLLOWUP_FIELD]["subject"] = f"Subject number {n} here"
        self.list(src, store)
        self.assertEqual(store.writes, 1)
        for entry in store.entries.values():
            mark = entry[gmail_mcp.FOLLOWUP_FIELD]
            self.assertEqual(
                (mark["attempted_at"], mark["checked_at"]),
                (int(NOW), int(NOW)))

    def test_a_dry_count_stamps_nothing(self):
        src = follow_source()
        store = store_for(src, THREAD_A)
        self.list(dict(src, _dry_run=True, _count_only=True), store)
        self.assertEqual(store.writes, 0)
        self.assertNotIn("attempted_at",
                         next(iter(store.entries.values()))[
                             gmail_mcp.FOLLOWUP_FIELD])


class StoreRecordManyTest(unittest.TestCase):
    def test_one_atomic_write_for_all_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = state.Store(tmp)
            with mock.patch.object(state, "write_atomic",
                                   wraps=state.write_atomic) as write:
                store.record_many({"a": {"memory": "created"},
                                   "b": {"memory": "updated"}})
            self.assertEqual(write.call_count, 1)
            self.assertEqual(set(state.Store(tmp).entries), {"a", "b"})
            store.record_many({})
            self.assertEqual(write.call_count, 1)

    def test_a_dry_run_store_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = state.Store(tmp, dry_run=True)
            store.record_many({"a": {"memory": "created"}})
            self.assertEqual(list(Path(tmp).rglob("*")), [])
            self.assertEqual(store.entries, {})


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
                      "newer:2d foo", "from:a older: 1d", "NEWER :1d",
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
        # The cursor moved on, and the retry is hours later than the overlap:
        # the thread's own check time still reaches back to the reply.
        self.connector.errors = lambda tool, args: False
        self.clock[0] += 5 * 3600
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
        lines = []
        with mock.patch("workspace_daemon.count_only.log", lines.append):
            self.run_spec(spec, dry_run=True, count_only=True)
        self.assertEqual(self.calls, [[SEARCH], [SEARCH]])
        # One message read plus the one follow-up search session.
        line = next(m for m in lines if m.startswith("count-only routine"))
        self.assertIn("1 Gmail thread(s), 2 planned message read session(s)",
                      line)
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

    def test_count_only_counts_followup_sessions_without_any_candidate(self):
        spec = self.spec()
        self.first_run(spec)
        # No reply: the follow-up search finds nothing and no thread is new.
        lines = []
        with mock.patch("workspace_daemon.count_only.log", lines.append):
            totals = self.run_spec(spec, dry_run=True, count_only=True)
        self.assertEqual(totals["processed"], 0)
        line = next(m for m in lines if m.startswith("count-only routine"))
        self.assertIn("0 new or changed item(s)", line)
        self.assertIn("1 planned gmail_mcp follow-up search session(s)", line)


if __name__ == "__main__":
    unittest.main()
