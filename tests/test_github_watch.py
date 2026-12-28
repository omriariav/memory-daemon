"""The `github` maintenance kind: watch PRs and issues with a mocked `gh`."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from workspace_daemon import config, github_watch, maintenance
from workspace_daemon.inbox import sources as inbox_sources


def routine(**overrides):
    cfg = {
        "kind": "github",
        "self": "me",
        "watch": [{"repo": "acme/widgets", "pr": 66},
                  {"repo": "acme/widgets", "issue": 65}],
    }
    cfg.update(overrides)
    return {
        "id": "gh-watch", "enabled": True, "description": "Watch GitHub.",
        "role": "maintenance", "schedule": {"every": "2h"},
        "maintenance": cfg,
    }


def problems(**overrides):
    return config.validate(routine(**overrides))


def comment(cid, who, body="hello", at="2026-01-02T10:00:00Z"):
    return {"id": cid, "author": {"login": who}, "body": body, "createdAt": at}


def review(rid, who, state="COMMENTED", body="", at="2026-01-02T11:00:00Z"):
    return {"id": rid, "author": {"login": who}, "body": body, "state": state,
            "submittedAt": at}


def pr(state="OPEN", decision="", comments=(), reviews=(), title="Add thing"):
    return {"state": state, "reviewDecision": decision,
            "comments": list(comments), "reviews": list(reviews),
            "mergedAt": None, "closedAt": None,
            "url": "https://github.com/acme/widgets/pull/66", "title": title}


def issue(state="OPEN", comments=(), title="A bug"):
    return {"state": state, "comments": list(comments), "closedAt": None,
            "url": "https://github.com/acme/widgets/issues/65", "title": title}


class FakeGh:
    """Stands in for github_watch._gh: answers by `pr view N` / `issue view N`,
    plus `auth token --user X` and `api user` for account pinning."""

    def __init__(self):
        self.pr = pr()
        self.issue = issue()
        self.releases = []
        self.error = None      # a WatchFailure message for every call
        self.calls = []
        # account -> token (what `gh auth token` gives); token -> its login
        self.tokens = {"me": "tok-me"}
        self.owners = {"tok-me": "me"}
        self.timeouts = []

    def __call__(self, argv, token=None, timeout=None):
        self.calls.append((list(argv), token))
        self.timeouts.append(timeout)
        if self.error:
            raise github_watch.WatchFailure(self.error)
        if argv[0] == "auth":
            user = argv[argv.index("--user") + 1]
            if user not in self.tokens:
                raise github_watch.WatchFailure("gh exited 1: no such account")
            return self.tokens[user] + "\n"
        if argv[0] == "api":
            return self.owners.get(token, "someone-else") + "\n"
        if argv[0] == "release":
            return json.dumps(self.releases)
        return json.dumps(self.pr if argv[0] == "pr" else self.issue)

    def views(self):
        return [a for a, _ in self.calls if a[0] in ("pr", "issue")]


class Fixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.gh = FakeGh()
        patch = mock.patch.object(github_watch, "_gh", self.gh)
        patch.start()
        self.addCleanup(patch.stop)

    def run_once(self, dry_run=False, base=None, **overrides):
        return maintenance.run(base or self.base, routine(**overrides),
                               dry_run=dry_run)

    def lines(self):
        path = self.base / "state" / "events.jsonl"
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text().splitlines()]

    def saved(self):
        path = github_watch.state_path(self.base, "gh-watch")
        return json.loads(path.read_text())["items"] if path.exists() else None


class ConfigTest(unittest.TestCase):
    def test_minimal_config_is_valid(self):
        self.assertEqual(problems(), [])

    def test_full_config_is_valid(self):
        self.assertEqual(problems(notify_on=["review"]), [])

    def test_repo_must_be_owner_name(self):
        for bad in ("widgets", "a/b/c", "", "acme/", "/x", "-a/b", "a/..",
                    "a b/c", 5, None):
            with self.subTest(bad=bad):
                got = problems(watch=[{"repo": bad, "pr": 1}])
                self.assertTrue(any(".repo" in p for p in got), got)

    def test_exactly_one_of_pr_or_issue(self):
        for entry in ({"repo": "a/b"}, {"repo": "a/b", "pr": 1, "issue": 2}):
            with self.subTest(entry=entry):
                self.assertTrue(any("exactly one of pr, issue or releases" in p
                                    for p in problems(watch=[entry])))

    def test_number_must_be_positive_int(self):
        for bad in (0, -3, "7", 1.5, True, None):
            with self.subTest(bad=bad):
                self.assertTrue(any("positive integer" in p for p in problems(
                    watch=[{"repo": "a/b", "pr": bad}])))

    def test_unknown_entry_key(self):
        self.assertTrue(any("unknown key" in p for p in problems(
            watch=[{"repo": "a/b", "pr": 1, "branch": "x"}])))

    def test_watch_must_be_nonempty_list_without_repeats(self):
        for bad in ([], "a/b#1", None):
            with self.subTest(bad=bad):
                self.assertTrue(any("maintenance.watch" in p
                                    for p in problems(watch=bad)))
        self.assertTrue(any("repeats" in p for p in problems(
            watch=[{"repo": "a/b", "pr": 1}, {"repo": "A/B", "pr": 1}])))

    def test_self_is_required_and_a_login(self):
        r = routine()
        del r["maintenance"]["self"]
        self.assertTrue(any("maintenance.self" in p for p in config.validate(r)))
        for bad in ("", "a b", "-x", 7, "x" * 40):
            with self.subTest(bad=bad):
                self.assertTrue(any("maintenance.self" in p
                                    for p in problems(self=bad)))

    def test_notify_on_values(self):
        for bad in ([], ["comment", "comment"], ["merge"], "comment"):
            with self.subTest(bad=bad):
                self.assertTrue(any("notify_on" in p
                                    for p in problems(notify_on=bad)))

    def test_unknown_maintenance_key(self):
        self.assertTrue(any("unknown key" in p for p in problems(command=["x"])))

    def test_example_file_validates(self):
        path = Path(__file__).resolve().parent.parent / "routines" / \
            "_example-github-pr-watch.yaml"
        self.assertEqual(config.validate(yaml.safe_load(path.read_text())), [])


class BaselineTest(Fixture):
    def test_first_run_records_baseline_and_emits_nothing(self):
        self.gh.pr = pr(comments=[comment("c1", "alice")],
                        reviews=[review("r1", "bob", "APPROVED")],
                        decision="APPROVED")
        self.gh.issue = issue(comments=[comment("c9", "alice")])
        report = self.run_once()
        self.assertEqual((report["baselined"], report["emitted"]), (2, 0))
        self.assertEqual(self.lines(), [])
        self.assertEqual(self.saved()["acme/widgets#pr66"]["seen"],
                         ["c1", "r1"])

    def test_second_run_without_news_emits_nothing(self):
        self.run_once()
        self.assertEqual(self.run_once()["emitted"], 0)
        self.assertEqual(self.lines(), [])

    def test_new_item_in_yaml_is_baselined_alone(self):
        self.run_once(watch=[{"repo": "acme/widgets", "pr": 66}])
        self.gh.issue = issue(comments=[comment("c1", "alice")])
        report = self.run_once()
        self.assertEqual((report["baselined"], report["emitted"]), (1, 0))

    def test_gh_called_with_documented_arguments(self):
        self.run_once()
        self.assertEqual(self.gh.views()[0], [
            "pr", "view", "66", "-R", "acme/widgets", "--json",
            "state,reviewDecision,reviews,comments,mergedAt,closedAt,url,title"])
        self.assertEqual(self.gh.views()[1], [
            "issue", "view", "65", "-R", "acme/widgets", "--json",
            "state,comments,closedAt,url,title"])


class ActivityTest(Fixture):
    def setUp(self):
        super().setUp()
        self.run_once()      # baseline

    def test_comment_by_another_user_emits_one_item_with_excerpt(self):
        body = "Please rename this " + "x" * 400
        self.gh.pr = pr(comments=[comment("c1", "alice", body)])
        report = self.run_once()
        self.assertEqual(report["emitted"], 1)
        (event,) = self.lines()
        self.assertEqual(event["source"], "github")
        self.assertIsNone(event["memory_id"])
        self.assertIn("acme/widgets#66", event["title"])
        self.assertIn("alice commented", event["title"])
        self.assertIn("Add thing", event["title"])
        details = event["details"]
        self.assertEqual((details["repo"], details["number"], details["type"]),
                         ("acme/widgets", 66, "pr"))
        self.assertEqual(details["url"],
                         "https://github.com/acme/widgets/pull/66")
        (row,) = details["activity"]
        self.assertTrue(row["excerpt"].startswith("Please rename this"))
        self.assertLessEqual(len(row["excerpt"]), github_watch.EXCERPT_CHARS)
        self.assertFalse(details["final"])
        self.assertEqual(self.run_once()["emitted"], 0)    # reported once

    def test_one_item_per_watched_item_with_several_actions(self):
        self.gh.pr = pr(comments=[comment("c1", "alice"),
                                  comment("c2", "alice",
                                          at="2026-01-02T10:05:00Z")],
                        reviews=[review("r1", "bob", "APPROVED")],
                        decision="APPROVED")
        self.gh.issue = issue(comments=[comment("c3", "carol")])
        self.assertEqual(self.run_once()["emitted"], 2)
        pr_event, issue_event = self.lines()
        self.assertIn("alice commented (2)", pr_event["title"])
        self.assertIn("bob reviewed: APPROVED", pr_event["title"])
        self.assertIn("review decision none -> APPROVED", pr_event["title"])
        self.assertEqual(issue_event["details"]["type"], "issue")

    def test_own_comment_and_bots_are_ignored(self):
        # `gh --json` gives GraphQL logins: bots carry no `[bot]` suffix.
        self.gh.pr = pr(comments=[comment("c1", "me"), comment("c2", "ME"),
                                  comment("c3", "dependabot")],
                        reviews=[review("r1", "me", "APPROVED"),
                                 review("r2", "github-actions", "COMMENTED"),
                                 review("r4", "ci[bot]", "COMMENTED")])
        self.gh.issue = issue(comments=[comment("c5", "codecov"),
                                        comment("c6", "Dependabot[bot]")])
        self.assertEqual(self.run_once()["emitted"], 0)
        self.assertEqual(self.lines(), [])
        # ...and they are recorded as seen, so they never surface later.
        self.assertEqual(sorted(self.saved()["acme/widgets#pr66"]["seen"]),
                         ["c1", "c2", "c3", "r1", "r2", "r4"])

    def test_ignore_list_is_configurable_and_replaces_the_default(self):
        self.gh.pr = pr(comments=[comment("c1", "renovate"),
                                  comment("c2", "dependabot")])
        self.assertEqual(self.run_once(ignore=["Renovate"])["emitted"], 1)
        (event,) = self.lines()
        self.assertIn("dependabot commented", event["title"])
        self.assertNotIn("renovate", event["title"])

    def test_empty_ignore_list_turns_the_defaults_off(self):
        self.gh.pr = pr(comments=[comment("c1", "dependabot")])
        self.assertEqual(self.run_once(ignore=[])["emitted"], 1)

    def test_changes_requested_review_emits(self):
        self.gh.pr = pr(decision="CHANGES_REQUESTED", reviews=[
            review("r1", "vlad", "CHANGES_REQUESTED", "Fix the race.")])
        self.assertEqual(self.run_once()["emitted"], 1)
        (event,) = self.lines()
        self.assertIn("vlad reviewed: CHANGES_REQUESTED", event["title"])
        self.assertEqual(event["details"]["activity"][0]["excerpt"],
                         "Fix the race.")

    def test_decision_change_needs_a_review_by_someone_else(self):
        # moved by nothing new, by my own review, or by a bot's: not news
        for index, batch in enumerate((
                [], [review("r1", "me", "APPROVED")],
                [review("r2", "github-actions", "APPROVED")])):
            with self.subTest(batch=index):
                self.gh.pr = pr(decision="APPROVED", reviews=batch)
                self.assertEqual(self.run_once()["emitted"], 0)
                self.gh.pr = pr()          # back to the baseline decision
                self.run_once()
        self.assertEqual(self.lines(), [])

    def test_decision_change_with_a_review_by_someone_else_is_reported(self):
        self.gh.pr = pr(decision="APPROVED", reviews=[
            review("r1", "me", "APPROVED"), review("r2", "bob", "APPROVED")])
        self.assertEqual(self.run_once()["emitted"], 1)
        title = self.lines()[0]["title"]
        self.assertIn("review decision none -> APPROVED", title)
        self.assertIn("bob reviewed: APPROVED", title)

    def test_suppressed_decision_change_is_not_reported_later(self):
        self.gh.pr = pr(decision="APPROVED",
                        reviews=[review("r1", "me", "APPROVED")])
        self.run_once()
        self.assertEqual(self.run_once()["emitted"], 0)
        self.assertEqual(self.saved()["acme/widgets#pr66"]["decision"],
                         "APPROVED")

    def test_excerpt_redacts_secrets_before_the_cut(self):
        secret = "sk-ant-api03-" + "A1b2C3d4" * 6
        self.gh.pr = pr(comments=[comment(
            "c1", "alice", "x" * 180 + " token " + secret)])
        self.run_once()
        excerpt = self.lines()[0]["details"]["activity"][0]["excerpt"]
        self.assertNotIn("A1b2C3d4", excerpt)

    def test_notify_on_filters_kinds_but_records_them_as_seen(self):
        self.gh.pr = pr(comments=[comment("c1", "alice")],
                        reviews=[review("r1", "bob", "APPROVED")])
        self.assertEqual(self.run_once(notify_on=["review"])["emitted"], 1)
        self.assertNotIn("commented", self.lines()[0]["title"])
        self.assertIn("c1", self.saved()["acme/widgets#pr66"]["seen"])
        self.assertEqual(self.run_once(notify_on=["review"])["emitted"], 0)

    def test_body_is_plain_one_line_excerpt(self):
        self.gh.pr = pr(comments=[comment(
            "c1", "alice",
            "line1\n\x1b[31mred\x1b[0m\u202eevil\t[x](http://y)")])
        self.run_once()
        excerpt = self.lines()[0]["details"]["activity"][0]["excerpt"]
        self.assertNotRegex(excerpt, "[\x00-\x1f\x7f\u202e]")
        self.assertEqual(self.lines()[0]["details"]["untrusted"], True)

    def test_deleted_author_counts_as_someone_else(self):
        self.gh.issue = issue(comments=[{"id": "c1", "author": None,
                                         "body": "hi", "createdAt": ""}])
        self.assertEqual(self.run_once()["emitted"], 1)

    def test_dry_run_emits_and_saves_nothing(self):
        self.gh.pr = pr(comments=[comment("c1", "alice")])
        before = self.saved()
        self.assertEqual(self.run_once(dry_run=True)["emitted"], 0)
        self.assertEqual(self.lines(), [])
        self.assertEqual(self.saved(), before)
        self.assertEqual(self.run_once()["emitted"], 1)     # still pending

    def test_state_file_is_private(self):
        path = github_watch.state_path(self.base, "gh-watch")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class DoneTest(Fixture):
    def setUp(self):
        super().setUp()
        self.run_once()

    def test_merge_emits_once_then_item_is_skipped(self):
        self.gh.pr = pr(state="MERGED")
        self.assertEqual(self.run_once()["emitted"], 1)
        (event,) = self.lines()
        self.assertIn("merged", event["title"])
        self.assertIn("remove it from the routine YAML", event["title"])
        self.assertTrue(event["details"]["final"])
        self.assertTrue(self.saved()["acme/widgets#pr66"]["done"])
        self.gh.calls.clear()
        report = self.run_once()
        self.assertEqual((report["emitted"], report["skipped_done"]), (0, 1))
        self.assertEqual([a[0] for a in self.gh.views()], ["issue"])
        self.assertEqual(len(self.lines()), 1)

    def test_closed_issue_emits_once(self):
        self.gh.issue = issue(state="CLOSED")
        self.assertEqual(self.run_once()["emitted"], 1)
        self.assertIn("closed", self.lines()[0]["title"])
        self.assertEqual(self.run_once()["emitted"], 0)

    def test_without_state_in_notify_on_it_stops_quietly(self):
        self.gh.pr = pr(state="MERGED")
        self.assertEqual(self.run_once(notify_on=["comment"])["emitted"], 0)
        self.assertTrue(self.saved()["acme/widgets#pr66"]["done"])

    def test_already_finished_at_baseline_is_not_polled_again(self):
        self.gh.pr = pr(state="MERGED")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self.run_once(base=base)
            self.assertFalse((base / "state" / "events.jsonl").exists())
            self.gh.calls.clear()
            self.run_once(base=base)
            self.assertEqual([a[0] for a in self.gh.views()], ["issue"])

    def test_repeated_decision_flip_keeps_distinct_events(self):
        reviews = []
        for index, decision in enumerate((
                "APPROVED", "CHANGES_REQUESTED", "APPROVED",
                "CHANGES_REQUESTED")):
            reviews.append(review(f"r{index}", "bob", decision,
                                  at=f"2026-01-02T11:0{index}:00Z"))
            self.gh.pr = pr(decision=decision, reviews=list(reviews))
            self.run_once()
        ids = [e["id"] for e in self.lines()]
        self.assertEqual(len(ids), 4)
        self.assertEqual(len(set(ids)), 4)


class FailureTest(Fixture):
    def test_gh_failure_leaves_state_and_emits_nothing(self):
        self.run_once()
        before = github_watch.state_path(self.base, "gh-watch").read_text()
        self.gh.pr = pr(comments=[comment("c1", "alice")])
        self.gh.error = "gh exited 4: authentication required"
        with self.assertRaises(RuntimeError) as ctx:
            self.run_once()
        self.assertIn("authentication required", str(ctx.exception))
        self.assertEqual(self.lines(), [])
        self.assertEqual(
            github_watch.state_path(self.base, "gh-watch").read_text(), before)
        self.gh.error = None          # recovered: the news arrives now
        self.assertEqual(self.run_once()["emitted"], 1)

    def test_one_failing_item_does_not_block_the_others(self):
        self.run_once()
        self.gh.issue = issue(comments=[comment("c1", "alice")])
        real = self.gh.__call__

        def flaky(argv, token=None, timeout=None):
            if argv[0] == "pr":
                raise github_watch.WatchFailure("boom")
            return real(argv, token, timeout)
        with mock.patch.object(github_watch, "_gh", flaky):
            with self.assertRaises(RuntimeError):
                self.run_once()
        self.assertEqual(len(self.lines()), 1)
        self.assertEqual(self.lines()[0]["details"]["type"], "issue")

    def test_failure_on_first_run_creates_no_state(self):
        self.gh.error = "network"
        with self.assertRaises(RuntimeError):
            self.run_once()
        self.assertIsNone(self.saved())

    def test_unusable_gh_output_is_a_failure(self):
        self.run_once()
        for out in ("not json", "[]", json.dumps({"comments": []}),
                    json.dumps(pr(comments=[{"author": {"login": "a"}}]))):
            with self.subTest(out=out):
                real = self.gh.__call__

                def odd(argv, token=None, timeout=None, o=out, real=real):
                    return real(argv, token, timeout) \
                        if argv[0] in ("auth", "api") else o
                with mock.patch.object(github_watch, "_gh", odd):
                    with self.assertRaises(RuntimeError):
                        self.run_once()
        self.assertEqual(self.lines(), [])

    def test_damaged_state_rebaselines_without_backfill(self):
        self.run_once()
        github_watch.state_path(self.base, "gh-watch").write_text("{not json")
        self.gh.pr = pr(comments=[comment("c1", "alice")])
        self.assertEqual(self.run_once()["emitted"], 0)
        self.assertEqual(self.lines(), [])


class GhProcessTest(unittest.TestCase):
    """_gh itself: missing binary, non-zero exit, timeout."""

    def test_missing_binary(self):
        with mock.patch.object(github_watch.shell, "optional_bin",
                               return_value=None):
            with self.assertRaises(github_watch.WatchFailure) as ctx:
                github_watch._gh(["pr", "view", "1"])
        self.assertIn("gh not found", str(ctx.exception))

    def test_nonzero_exit_and_timeout(self):
        done = subprocess.CompletedProcess([], 1, "", "gh: not logged in")
        with mock.patch.object(github_watch.shell, "optional_bin",
                               return_value="/x/gh"), \
                mock.patch.object(github_watch.subprocess, "run",
                                  return_value=done):
            with self.assertRaises(github_watch.WatchFailure) as ctx:
                github_watch._gh(["pr", "view", "1"])
        self.assertIn("not logged in", str(ctx.exception))
        with mock.patch.object(github_watch.shell, "optional_bin",
                               return_value="/x/gh"), \
                mock.patch.object(
                    github_watch.subprocess, "run",
                    side_effect=subprocess.TimeoutExpired("gh", 1)):
            with self.assertRaises(github_watch.WatchFailure):
                github_watch._gh(["pr", "view", "1"])

    def test_runs_without_a_shell_prompt_or_stdin(self):
        done = subprocess.CompletedProcess([], 0, "{}", "")
        with mock.patch.object(github_watch.shell, "optional_bin",
                               return_value="/x/gh"), \
                mock.patch.object(github_watch.subprocess, "run",
                                  return_value=done) as run:
            github_watch._gh(["pr", "view", "1"])
        args, kwargs = run.call_args
        self.assertEqual(args[0][0], "/x/gh")
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["env"]["GH_PROMPT_DISABLED"], "1")
        self.assertIn("timeout", kwargs)

    def test_child_env_is_pinned_to_github_com_and_drops_the_rest(self):
        done = subprocess.CompletedProcess([], 0, "{}", "")
        inherited = {"PATH": "/bin", "HOME": "/nonexistent-home", "GH_TOKEN": "work",
                     "GITHUB_TOKEN": "work", "GH_HOST": "ghe.example.com",
                     "GH_CONFIG_DIR": "/elsewhere", "AWS_SECRET": "s"}
        with mock.patch.dict(github_watch.os.environ, inherited, clear=True), \
                mock.patch.object(github_watch.shell, "optional_bin",
                                  return_value="/x/gh"), \
                mock.patch.object(github_watch.subprocess, "run",
                                  return_value=done) as run:
            github_watch._gh(["pr", "view", "1"])
            env = run.call_args.kwargs["env"]
            self.assertEqual(env["PATH"], "/bin")
            self.assertEqual(env["HOME"], "/nonexistent-home")
            self.assertEqual(env["GH_HOST"], "github.com")
            for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR",
                         "AWS_SECRET"):
                self.assertNotIn(name, env)
            github_watch._gh(["api", "user"], token="tok")
            self.assertEqual(run.call_args.kwargs["env"]["GH_TOKEN"], "tok")


class AccountTest(Fixture):
    def test_account_token_is_used_only_for_the_item_calls(self):
        self.run_once(account="me")
        by_kind = {a[0]: t for a, t in self.gh.calls}
        self.assertIsNone(by_kind["auth"])         # fetched without a token
        self.assertEqual(by_kind["api"], "tok-me")
        self.assertEqual(by_kind["pr"], "tok-me")
        self.assertEqual(by_kind["issue"], "tok-me")
        auth = next(a for a, _ in self.gh.calls if a[0] == "auth")
        self.assertEqual(auth, ["auth", "token", "--hostname", "github.com",
                                "--user", "me"])
        # checked once per run, not per item
        self.assertEqual(sum(1 for a, _ in self.gh.calls if a[0] == "api"), 1)

    def test_unset_account_defaults_to_self(self):
        self.gh.tokens = {"me": "tok-me"}
        self.run_once()                              # no `account:` in the YAML
        auth = [a for a, _ in self.gh.calls if a[0] == "auth"]
        self.assertEqual(auth, [["auth", "token", "--hostname", "github.com",
                                 "--user", "me"]])
        self.assertTrue(all(t == "tok-me" for a, t in self.gh.calls
                            if a[0] in ("api", "pr", "issue")))

    def test_the_active_account_is_never_used(self):
        self.gh.tokens = {}                          # gh has no such account
        with self.assertRaises(RuntimeError):
            self.run_once()
        self.assertEqual(self.gh.views(), [])

    def test_explicit_account_wins_over_self(self):
        self.gh.tokens = {"other": "tok-other"}
        self.gh.owners = {"tok-other": "other"}
        self.run_once(account="other")
        auth = [a for a, _ in self.gh.calls if a[0] == "auth"]
        self.assertEqual([a[-1] for a in auth], ["other"])
        self.assertTrue(all(t == "tok-other" for a, t in self.gh.calls
                            if a[0] in ("pr", "issue")))

    def test_token_answering_as_another_login_fails_every_item(self):
        self.run_once(account="me")        # baseline
        before = github_watch.state_path(self.base, "gh-watch").read_text()
        self.gh.owners = {"tok-me": "work-account"}
        self.gh.pr = pr(comments=[comment("c1", "alice")])
        self.gh.calls.clear()
        with self.assertRaises(RuntimeError) as ctx:
            self.run_once(account="me")
        self.assertIn("belongs to", str(ctx.exception))
        self.assertEqual(self.gh.views(), [])         # nothing was read
        self.assertEqual(self.lines(), [])
        self.assertEqual(
            github_watch.state_path(self.base, "gh-watch").read_text(), before)

    def test_login_match_ignores_case(self):
        self.gh.owners = {"tok-me": "ME"}
        self.assertEqual(self.run_once(account="me")["baselined"], 2)

    def test_account_gh_does_not_know_is_a_failure(self):
        with self.assertRaises(RuntimeError) as ctx:
            self.run_once(account="nobody")
        self.assertIn("no such account", str(ctx.exception))
        self.assertIsNone(self.saved())

    def test_empty_token_is_a_failure(self):
        self.gh.tokens = {"me": "  "}
        with self.assertRaises(RuntimeError):
            self.run_once(account="me")

    def test_token_never_reaches_the_log_or_error(self):
        self.gh.owners = {"tok-me": "other"}
        with self.assertRaises(RuntimeError) as ctx:
            self.run_once(account="me")
        self.assertNotIn("tok-me", str(ctx.exception))

    def test_validation(self):
        for bad in ("", "a b", 5, "-x", ["me"]):
            with self.subTest(account=bad):
                self.assertTrue(any("maintenance.account" in p
                                    for p in problems(account=bad)))
        self.assertEqual(problems(account="me"), [])
        for bad in ("dependabot", [1], ["a b"], ["ok", ""]):
            with self.subTest(ignore=bad):
                self.assertTrue(any("maintenance.ignore" in p
                                    for p in problems(ignore=bad)))
        self.assertEqual(problems(ignore=["renovate", "x[bot]"]), [])
        self.assertEqual(problems(ignore=[]), [])


class DeadlineTest(Fixture):
    def setUp(self):
        super().setUp()
        self.now = [0.0]
        patch = mock.patch.object(github_watch, "_clock", lambda: self.now[0])
        patch.start()
        self.addCleanup(patch.stop)

    def slow(self, seconds, kinds=("pr", "issue")):
        """A _gh that takes `seconds` of fake time for calls of `kinds`."""
        real = self.gh.__call__

        def call(argv, token=None, timeout=None):
            if argv[0] in kinds:
                self.now[0] += seconds
            return real(argv, token, timeout)
        return call

    def watch3(self):
        return [{"repo": "acme/widgets", "pr": n} for n in (1, 2, 3)]

    def test_items_not_reached_fail_and_keep_their_state(self):
        self.run_once()                               # baseline, fast
        self.gh.pr = pr(comments=[comment("c1", "alice")])
        self.gh.issue = issue(comments=[comment("c2", "bob")])
        with mock.patch.object(github_watch, "_gh", self.slow(125)):
            with self.assertRaises(RuntimeError) as ctx:
                self.run_once()
        # the PR was read (it took the whole budget); the issue was not reached
        self.assertIn("run limit", str(ctx.exception))
        self.assertEqual([e["details"]["type"] for e in self.lines()], ["pr"])
        self.assertNotIn("c2", self.saved()["acme/widgets#issue65"]["seen"])
        self.assertEqual(self.run_once()["emitted"], 1)   # next run: the issue

    def test_each_call_is_bounded_by_what_is_left(self):
        watch = self.watch3()
        self.run_once(watch=watch)                    # baseline, fast
        self.gh.timeouts.clear()
        with mock.patch.object(github_watch, "_gh", self.slow(70)):
            with self.assertRaises(RuntimeError) as ctx:
                self.run_once(watch=watch)
        self.assertIn("1 problem(s)", str(ctx.exception))
        # auth token, api user, view 1 (70 s), view 2 (50 s left)
        self.assertEqual(self.gh.timeouts, [60, 60, 60, 50])

    def test_time_is_rechecked_between_the_two_account_calls(self):
        with mock.patch.object(github_watch, "_gh",
                               self.slow(70, kinds=("auth",))):
            self.run_once()
        # `auth token` took 70 s, so `api user` got the 50 s left
        self.assertEqual(self.gh.timeouts[:2], [60, 50])

    def test_account_check_fails_closed_when_time_runs_out(self):
        self.run_once()
        before = github_watch.state_path(self.base, "gh-watch").read_text()
        self.gh.pr = pr(comments=[comment("c1", "alice")])
        self.gh.calls.clear()
        with mock.patch.object(github_watch, "_gh",
                               self.slow(121, kinds=("auth",))):
            with self.assertRaises(RuntimeError) as ctx:
                self.run_once()
        self.assertIn("run limit", str(ctx.exception))
        self.assertFalse(any(a[0] in ("api", "pr", "issue")
                             for a, _ in self.gh.calls))    # nothing unchecked
        self.assertEqual(self.lines(), [])
        self.assertEqual(
            github_watch.state_path(self.base, "gh-watch").read_text(), before)

    def test_a_quick_run_is_unaffected(self):
        self.assertEqual(self.run_once()["failed"], 0)

    def test_the_start_item_rotates_so_the_same_tail_does_not_time_out(self):
        watch = self.watch3()
        self.run_once(watch=watch)                    # baseline: all reached
        self.assertEqual(self.cursor(), 0)
        reached = []
        for _ in range(4):
            self.gh.calls.clear()
            # the deadline allows exactly one item per run
            with mock.patch.object(github_watch, "_gh", self.slow(130)):
                with self.assertRaises(RuntimeError):
                    self.run_once(watch=watch)
            reached.append([a[2] for a in self.gh.views()])
        self.assertEqual(reached, [["1"], ["2"], ["3"], ["1"]])
        self.assertEqual(self.cursor(), 1)

    def test_a_complete_run_resets_the_cursor_and_dry_run_keeps_it(self):
        watch = self.watch3()
        self.run_once(watch=watch)
        with mock.patch.object(github_watch, "_gh", self.slow(130)):
            with self.assertRaises(RuntimeError):
                self.run_once(watch=watch)
            self.assertEqual(self.cursor(), 1)
            with self.assertRaises(RuntimeError):
                self.run_once(watch=watch, dry_run=True)
        self.assertEqual(self.cursor(), 1)
        self.run_once(watch=watch)                    # fast: reaches them all
        self.assertEqual(self.cursor(), 0)

    def cursor(self):
        path = github_watch.state_path(self.base, "gh-watch")
        return json.loads(path.read_text())["cursor"]


class EpochTest(Fixture):
    def event_ids(self):
        return [e["id"] for e in self.lines()]

    def test_epoch_is_created_with_the_state_and_kept(self):
        self.run_once()
        path = github_watch.state_path(self.base, "gh-watch")
        epoch = json.loads(path.read_text())["epoch"]
        self.assertRegex(epoch, "^[0-9a-f]{12}$")
        self.gh.pr = pr(comments=[comment("c1", "alice")])
        self.run_once()
        self.assertEqual(json.loads(path.read_text())["epoch"], epoch)

    def test_reset_state_cannot_reproduce_an_earlier_event_id(self):
        self.run_once()
        self.gh.pr = pr(comments=[comment("c1", "alice")])
        self.run_once()                                # event 1, n=1
        path = github_watch.state_path(self.base, "gh-watch")
        old_epoch = json.loads(path.read_text())["epoch"]
        path.unlink()                                  # state lost
        self.gh.pr = pr()
        self.run_once()                                # baseline again
        self.gh.pr = pr(comments=[comment("c1", "alice")])
        self.run_once()                                # same activity, n=1
        ids = self.event_ids()
        self.assertEqual(len(ids), 2)
        self.assertNotEqual(ids[0], ids[1])
        self.assertNotEqual(json.loads(path.read_text())["epoch"], old_epoch)

    def test_a_repeat_within_one_epoch_has_the_same_id(self):
        self.run_once()
        self.gh.pr = pr(comments=[comment("c1", "alice")])
        with mock.patch.object(github_watch, "save_state",
                               side_effect=OSError("disk")):
            with self.assertRaises(RuntimeError):
                self.run_once()                        # emitted, not saved
        self.run_once()                                # repeats it
        ids = self.event_ids()
        self.assertEqual(len(ids), 2)
        self.assertEqual(ids[0], ids[1])               # readers drop it


class NoModelTest(unittest.TestCase):
    def test_kind_never_uses_the_claude_bridge(self):
        self.assertFalse(config.uses_claude_bridge(routine()))


class InboxRowTest(Fixture):
    def item(self, event):
        return inbox_sources.event_to_item(
            event, inbox_sources.parse_iso(event["ts"]))

    def test_event_becomes_one_inbox_row(self):
        self.run_once()
        self.gh.pr = pr(comments=[comment("c1", "alice", "Looks odd")],
                        reviews=[review("r1", "bob", "CHANGES_REQUESTED",
                                        "Fix it")])
        self.run_once()
        (event,) = self.lines()
        item = self.item(event)
        self.assertEqual(item["source"], "other")
        self.assertEqual(item["where"], "acme/widgets#66")
        self.assertEqual(item["sender"], "alice, bob")
        self.assertEqual(item["link"],
                         "https://github.com/acme/widgets/pull/66")
        self.assertIn("open", item["actions"])
        texts = [t["text"] for t in item["thread"]]
        self.assertIn("commented: Looks odd", texts)
        self.assertIn("reviewed: CHANGES_REQUESTED: Fix it", texts)

    def test_open_link_only_for_github_com(self):
        self.run_once()
        self.gh.pr = pr(comments=[comment("c1", "alice")])
        self.run_once()
        event = self.lines()[0]
        for url, ok in (
                ("https://github.com/acme/widgets/pull/66", True),
                ("http://github.com/acme/widgets/pull/66", False),
                ("https://evil.example/acme/widgets/pull/66", False),
                ("https://github.com.evil.example/x", False),
                ("https://github.com:8443/x", False),
                ("https://ghe.example.com/acme/widgets/pull/66", False)):
            with self.subTest(url=url):
                changed = dict(event, details=dict(event["details"], url=url))
                item = self.item(changed)
                self.assertEqual(item["link"], url if ok else None)
                self.assertEqual("open" in item["actions"], ok)

    def test_final_row_says_to_remove_the_entry(self):
        self.run_once()
        self.gh.pr = pr(state="MERGED")
        self.run_once()
        item = self.item(self.lines()[0])
        self.assertIn("Remove this entry", item["thread"][-1]["text"])

    def test_row_listed_by_load_events(self):
        self.run_once()
        self.gh.issue = issue(comments=[comment("c1", "alice")])
        self.run_once()
        res = inbox_sources.load_events(self.base)
        self.assertEqual(len(res.items), 1)


def rel(tag, prerelease=False, at="2026-12-27T12:00:00Z", name=None,
        draft=False, created=None):
    return {"tagName": tag, "name": tag if name is None else name,
            "isPrerelease": prerelease, "isDraft": draft, "publishedAt": at,
            "createdAt": created or at}


RELEASES = [{"repo": "acme/cli", "releases": "stable"}]


class ReleaseConfigTest(unittest.TestCase):
    def test_valid_modes(self):
        for mode in ("stable", "all"):
            self.assertEqual(
                problems(watch=[{"repo": "acme/cli", "releases": mode}]), [])

    def test_bad_mode_and_mixed_kinds(self):
        for entry in ({"repo": "a/b", "releases": "latest"},
                      {"repo": "a/b", "releases": True},
                      {"repo": "a/b", "releases": "stable", "pr": 1}):
            with self.subTest(entry=entry):
                self.assertTrue(problems(watch=[entry]))

    def test_key(self):
        self.assertEqual(github_watch.item_key(RELEASES[0]), "acme/cli#releases")


class ReleaseTest(Fixture):
    def test_baseline_then_new_stable_only(self):
        self.gh.releases = [rel("v1.58.0"), rel("v1.58.0-gitfcaef0.0")]
        report = self.run_once(watch=RELEASES)
        self.assertEqual((report["baselined"], self.lines()), (1, []))
        self.gh.releases = [
            rel("v1.59.0-git46bd25.0", at="2026-12-27T12:37:00Z"),
            rel("v1.59.0", at="2026-12-27T13:00:00Z", name="Widgets CLI 1.59"),
            rel("v1.60.0-rc.1", prerelease=True),
            rel("v1.58.0"), rel("v1.58.0-gitfcaef0.0")]
        self.run_once(watch=RELEASES)
        (event,) = self.lines()
        self.assertEqual(event["source"], "github")
        acts = event["details"]["activity"]
        self.assertEqual([a["what"] for a in acts], ["released v1.59.0"])
        self.assertEqual(acts[0]["excerpt"], "Widgets CLI 1.59")
        self.assertEqual(event["details"]["url"],
                         "https://github.com/acme/cli/releases/tag/v1.59.0")
        self.assertIn("acme/cli releases: released v1.59.0", event["title"])
        self.run_once(watch=RELEASES)         # nothing new: no second event
        self.assertEqual(len(self.lines()), 1)
        self.assertEqual(self.gh.views(), [])  # no pr or issue was read

    def test_branch_builds_never_notify_in_stable(self):
        self.gh.releases = [rel("v1.0.0")]
        self.run_once(watch=RELEASES)
        self.gh.releases = [rel(f"v1.1.0-git{i:06x}.0") for i in range(5)] \
            + [rel("v1.0.0")]
        self.run_once(watch=RELEASES)
        self.assertEqual(self.lines(), [])
        self.assertEqual(self.saved()["acme/cli#releases"]["known"], ["v1.0.0"])

    def test_all_mode_reports_every_new_release(self):
        watch = [{"repo": "acme/cli", "releases": "all"}]
        self.gh.releases = [rel("v1.0.0")]
        self.run_once(watch=watch)
        self.gh.releases = [rel("v1.1.0-rc.1", prerelease=True,
                                at="2026-12-27T13:00:00Z"),
                            rel("v1.0.1", at="2026-12-27T12:30:00Z"),
                            rel("v1.0.0")]
        self.run_once(watch=watch)
        (event,) = self.lines()
        self.assertEqual([a["what"] for a in event["details"]["activity"]],
                         ["released v1.1.0-rc.1", "released v1.0.1"])

    def test_drafts_are_skipped(self):
        self.gh.releases = [rel("v1.0.0")]
        self.run_once(watch=RELEASES)
        self.gh.releases = [rel("v2.0.0", draft=True), rel("v1.0.0")]
        self.run_once(watch=RELEASES)
        self.assertEqual(self.lines(), [])

    def test_tag_back_in_the_list_is_not_news_again(self):
        self.gh.releases = [rel("v1.0.0"), rel("v0.9.0")]
        self.run_once(watch=RELEASES)
        self.gh.releases = [rel("v1.0.0")]   # v0.9.0 fell out of the list
        self.run_once(watch=RELEASES)
        self.gh.releases = [rel("v1.0.0"), rel("v0.9.0")]   # and came back
        self.run_once(watch=RELEASES)
        self.assertEqual(self.lines(), [])

    def test_prerelease_announced_when_it_turns_stable(self):
        self.gh.releases = [rel("v1.0.0")]
        self.run_once(watch=RELEASES)
        self.gh.releases = [rel("v2.0.0", prerelease=True), rel("v1.0.0")]
        self.run_once(watch=RELEASES)
        self.assertEqual(self.lines(), [])
        self.gh.releases = [rel("v2.0.0"), rel("v1.0.0")]
        self.run_once(watch=RELEASES)
        (event,) = self.lines()
        self.assertEqual(event["details"]["activity"][0]["what"],
                         "released v2.0.0")

    def test_known_is_capped(self):
        prev = {"known": [f"v0.{i}" for i in range(github_watch.KNOWN_MAX)]}
        new, act, _ = github_watch.evaluate_releases(
            prev, github_watch.observe_releases([rel("v9.0")]), "stable")
        self.assertEqual(len(new["known"]), github_watch.KNOWN_MAX)
        self.assertEqual(new["known"][-1], "v9.0")
        self.assertEqual(len(act), 1)

    def test_gap_warns(self):
        limit = github_watch.RELEASE_LIMIT
        self.gh.releases = [rel("v1.0.0", created="2026-12-01T00:00:00Z")]
        self.run_once(watch=RELEASES)
        self.gh.releases = [rel(f"v1.1.0-git{i:06x}.0",
                                created="2026-12-20T00:00:00Z")
                            for i in range(limit)]
        with mock.patch.object(github_watch, "log") as log:
            self.run_once(watch=RELEASES)
        self.assertTrue(any("may have been missed" in str(c)
                            for c in log.call_args_list))
        # a full read that still reaches back to the last one: no warning
        self.gh.releases = [rel(f"v1.2.0-git{i:06x}.0",
                                created="2026-12-21T00:00:00Z")
                            for i in range(limit - 1)] + [
            rel("v1.1.0-git000000.0", created="2026-12-20T00:00:00Z")]
        with mock.patch.object(github_watch, "log") as log:
            self.run_once(watch=RELEASES)
        self.assertFalse(any("may have been missed" in str(c)
                             for c in log.call_args_list))

    def test_gap_after_an_empty_baseline(self):
        self.gh.releases = []
        self.run_once(watch=RELEASES)
        self.gh.releases = [rel(f"v1.1.0-git{i:06x}.0")
                            for i in range(github_watch.RELEASE_LIMIT)]
        with mock.patch.object(github_watch, "log") as log:
            self.run_once(watch=RELEASES)
        self.assertTrue(any("may have been missed" in str(c)
                            for c in log.call_args_list))

    def test_odd_tag_is_skipped_not_fatal(self):
        self.gh.releases = [rel("v1.0.0")]
        self.run_once(watch=RELEASES)
        self.gh.releases = [rel("x" * 200), rel("v1.0.1\u202e"),
                            rel("v1.1.0"), rel("v1.0.0"), {"name": "no tag"}]
        self.run_once(watch=RELEASES)
        (event,) = self.lines()
        self.assertEqual([a["what"] for a in event["details"]["activity"]],
                         ["released v1.1.0"])

    def test_unicode_digits_are_not_stable(self):
        self.assertFalse(github_watch.release_wanted(
            {"tag": "v\u0661.\u0662", "prerelease": False}, "stable"))

    def test_url_encodes_the_tag(self):
        for tag, want in (("a#b", "a%23b"),
                          ("%2e%2e/%2e%2e/evil/repo",
                           "%252e%252e/%252e%252e/evil/repo")):
            with self.subTest(tag=tag):
                event = github_watch.build_release_event(
                    "r", {"repo": "acme/cli", "releases": "all"},
                    [{"who": "", "what": f"released {tag}", "at": "",
                      "excerpt": "", "id": f"release:{tag}", "tag": tag}],
                    1, "0" * 12)
                self.assertEqual(
                    event["details"]["url"],
                    f"https://github.com/acme/cli/releases/tag/{want}")

    def test_dry_run_and_emit_retry_keep_the_id(self):
        self.gh.releases = [rel("v1.0.0")]
        self.run_once(watch=RELEASES)
        before = self.saved()
        self.gh.releases = [rel("v1.1.0"), rel("v1.0.0")]
        self.run_once(watch=RELEASES, dry_run=True)
        self.assertEqual((self.lines(), self.saved()), ([], before))
        with mock.patch.object(github_watch.event_stream, "emit",
                               return_value=False):
            with self.assertRaises(RuntimeError):
                self.run_once(watch=RELEASES)
        self.assertEqual(self.saved(), before)
        self.run_once(watch=RELEASES)
        self.assertEqual(len(self.lines()), 1)

    def test_gh_command_reads_releases_only(self):
        self.gh.releases = []
        self.run_once(watch=RELEASES)
        argv = [a for a, _ in self.gh.calls if a[0] == "release"][0]
        self.assertEqual(argv[:5], ["release", "list", "-R", "acme/cli",
                                    "--exclude-drafts"])
        self.assertIn("--json", argv)

    def test_odd_output_is_a_failure_and_keeps_state(self):
        self.gh.releases = [rel("v1.0.0")]
        self.run_once(watch=RELEASES)
        before = self.saved()
        for bad in ({"tagName": "x"}, ["str"], [None]):
            with self.subTest(bad=bad):
                self.gh.releases = bad
                with self.assertRaises(RuntimeError):
                    self.run_once(watch=RELEASES)
                self.assertEqual(self.saved(), before)

    def test_mixed_with_a_pr(self):
        watch = RELEASES + [{"repo": "acme/widgets", "pr": 66}]
        self.gh.releases = [rel("v1.0.0")]
        self.run_once(watch=watch)
        self.gh.releases = [rel("v1.1.0"), rel("v1.0.0")]
        self.gh.pr = pr(comments=[comment("c1", "alice")])
        self.run_once(watch=watch)
        self.assertEqual(len(self.lines()), 2)

    def test_inbox_row(self):
        self.gh.releases = [rel("v1.0.0")]
        self.run_once(watch=RELEASES)
        self.gh.releases = [rel("v1.1.0"), rel("v1.0.0")]
        self.run_once(watch=RELEASES)
        event = self.lines()[0]
        item = inbox_sources.event_to_item(
            event, inbox_sources.parse_iso(event["ts"]))
        self.assertEqual(item["where"], "acme/cli releases")
        self.assertEqual(item["link"],
                         "https://github.com/acme/cli/releases/tag/v1.1.0")
        self.assertIn("released v1.1.0", [t["text"] for t in item["thread"]])


class ReservedSourceTest(unittest.TestCase):
    def test_external_events_cannot_claim_github(self):
        from workspace_daemon import external_events
        got = external_events.config_problems(
            "x", {"command": ["a"], "source": "github"})
        self.assertTrue(any("built-in producer" in p for p in got))


if __name__ == "__main__":
    unittest.main()
