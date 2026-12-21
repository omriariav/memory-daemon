import contextlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from workspace_daemon import claude_bridge, claude_bridge_hook, llm, shell

TOOL_A = "mcp__claude_ai_Example__list_items"
TOOL_B = "mcp__claude_ai_Example__get_item"
SECRET_PROMPT = "PROMPT-SECRET-7731"
SECRET_OUTPUT = "STUB-STDOUT-SECRET-9042"

STUB = textwrap.dedent(
    """\
    #!%(python)s
    import json, os, sys, time
    d = os.environ["STUB_DIR"]
    n = len([f for f in os.listdir(d) if f.startswith("argv-")]) + 1
    with open(os.path.join(d, "argv-%%d.json" %% n), "w") as f:
        json.dump(sys.argv[1:], f)
    with open(os.path.join(d, "cwd-%%d.txt" %% n), "w") as f:
        f.write(os.getcwd())
    settings = sys.argv[sys.argv.index("--settings") + 1]
    with open(os.path.join(d, "settings-%%d.json" %% n), "w") as f:
        f.write(open(settings).read())
    if os.path.exists(os.path.join(d, "noread")):
        time.sleep(30)
    with open(os.path.join(d, "stdin-%%d.txt" %% n), "w") as f:
        f.write(sys.stdin.read())
    if os.path.exists(os.path.join(d, "sleep")):
        time.sleep(30)
    stream = os.path.join(d, "stream-%%d.jsonl" %% n)
    if not os.path.exists(stream):
        stream = os.path.join(d, "stream-last.jsonl")
    sys.stdout.write(open(stream).read())
    code = os.path.join(d, "exit")
    sys.exit(int(open(code).read()) if os.path.exists(code) else 0)
    """
)


def line(obj):
    return json.dumps(obj) + "\n"


def init(tools=("ToolSearch", "Read", "Glob", "Grep")):
    return line({"type": "system", "subtype": "init", "tools": list(tools)})


def tool_use(use_id, name, tool_input=None):
    return line({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": use_id, "name": name,
         "input": tool_input or {}}]}})


def tool_result(use_id, content, is_error=False):
    block = {"type": "tool_result", "tool_use_id": use_id, "content": content}
    if is_error:
        block["is_error"] = True
    return line({"type": "user", "message": {"content": [block]}})


def result(subtype="success", is_error=False, denials=None, text="done"):
    return line({
        "type": "result", "subtype": subtype, "is_error": is_error,
        "num_turns": 2, "duration_ms": 5, "total_cost_usd": 0.01,
        "usage": {"input_tokens": 11, "output_tokens": 7},
        "permission_denials": denials or [], "result": text,
    })


def good_stream(tool=TOOL_A, content="item one", extra=""):
    return (
        init()
        + tool_use("t1", "ToolSearch", {"query": f"select:{tool}"})
        + tool_result("t1", [{"type": "tool_reference", "tool_name": tool}])
        + tool_use("t2", tool, {"q": "x"})
        + tool_result("t2", content)
        + extra
        + result()
    )


class BridgeBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base = self.root / "base"
        self.base.mkdir()
        self.stub_dir = self.root / "stub"
        self.stub_dir.mkdir()
        self.stub = self.root / "claude"
        self.stub.write_text(STUB % {"python": sys.executable})
        self.stub.chmod(self.stub.stat().st_mode | stat.S_IXUSR)
        env = mock.patch.dict(os.environ, {
            "WORKSPACE_DAEMON_CLAUDE_BIN": str(self.stub),
            "STUB_DIR": str(self.stub_dir),
        })
        env.start()
        self.addCleanup(env.stop)

    def stream(self, text, n="last"):
        (self.stub_dir / f"stream-{n}.jsonl").write_text(text)

    def invocations(self):
        return len(list(self.stub_dir.glob("argv-*.json")))

    def argv(self, n=1):
        return json.loads((self.stub_dir / f"argv-{n}.json").read_text())

    def usage_lines(self):
        path = self.base / "state" / "claude-usage.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()]


class UsageScopeAndBudgetTest(BridgeBase):
    def test_usage_scope_tags_log_lines_and_resets(self):
        self.stream(good_stream())
        with claude_bridge.usage_scope("alpha"):
            claude_bridge.call_tools(
                SECRET_PROMPT, {TOOL_A: {}}, base_dir=self.base,
                connect_delay=0,
            )
        claude_bridge.call_tools(
            SECRET_PROMPT, {TOOL_A: {}}, base_dir=self.base, connect_delay=0,
        )
        first, second = self.usage_lines()
        self.assertEqual(first["routine"], "alpha")
        self.assertNotIn("routine", second)

    def write_spend(self, cost):
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        path = self.base / "state" / "claude-usage.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"ts": ts, "total_cost_usd": cost}) + "\n")

    def test_global_cap_refuses_before_spawning(self):
        self.stream(good_stream())
        self.write_spend(3.0)
        (self.base / "state" / "budget.yaml").write_text(
            "daily_usd: 2\nday_timezone: UTC\n")
        with self.assertRaisesRegex(
                claude_bridge.BridgeError, "^daily budget exhausted$"):
            claude_bridge.call_tools(
                SECRET_PROMPT, {TOOL_A: {}}, base_dir=self.base,
                connect_delay=0,
            )
        with self.assertRaises(claude_bridge.BridgeError):
            claude_bridge.complete(
                SECRET_PROMPT, model="haiku", base_dir=self.base)
        self.assertEqual(self.invocations(), 0)
        self.assertEqual(len(self.usage_lines()), 1)  # nothing new logged

    def test_global_refusal_is_a_budget_exhausted_error(self):
        self.write_spend(3.0)
        (self.base / "state" / "budget.yaml").write_text("daily_usd: 2\n")
        with self.assertRaises(claude_bridge.BudgetExhausted):
            claude_bridge.complete("p", model="haiku", base_dir=self.base)

    def test_scope_cap_refuses_only_that_routine(self):
        self.stream(good_stream())
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        path = self.base / "state" / "claude-usage.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(
            {"ts": ts, "total_cost_usd": 2.0, "routine": "alpha"}) + "\n")
        with claude_bridge.usage_scope("alpha", daily_usd=1.0) as scope:
            with self.assertRaises(claude_bridge.BudgetExhausted):
                claude_bridge.complete("p", model="haiku", base_dir=self.base)
            self.assertIsInstance(scope.stop, claude_bridge.BudgetExhausted)
            self.assertIs(claude_bridge.scope_stop(), scope.stop)
        with claude_bridge.usage_scope("beta", daily_usd=1.0):
            claude_bridge.call_tools(
                "p", {TOOL_A: {}}, base_dir=self.base, connect_delay=0)
        self.assertIsNone(claude_bridge.scope_stop())

    def test_pause_refuses_calls_unless_overridden(self):
        self.stream(good_stream())
        (self.base / "state").mkdir()
        (self.base / "state" / "PAUSED").write_text("hold on\n")
        with self.assertRaisesRegex(claude_bridge.PausedError, "hold on"):
            claude_bridge.call_tools(
                "p", {TOOL_A: {}}, base_dir=self.base, connect_delay=0)
        self.assertEqual(self.invocations(), 0)
        with claude_bridge.pause_override(True):
            out = claude_bridge.call_tools(
                "p", {TOOL_A: {}}, base_dir=self.base, connect_delay=0)
        self.assertEqual(out[0]["text"], "item one")

    def test_run_without_a_result_logs_its_budget_as_an_estimate(self):
        (self.stub_dir / "sleep").write_text("")
        with self.assertRaises(claude_bridge.BridgeError):
            claude_bridge.call_tools(
                "p", {TOOL_A: {}}, base_dir=self.base, connect_delay=0,
                timeout=1, attempts=1, max_budget_usd=0.4)
        entry = self.usage_lines()[0]
        self.assertIsNone(entry["total_cost_usd"])
        self.assertEqual(entry["cost_estimate_usd"], 0.4)
        self.assertAlmostEqual(
            claude_bridge.spent_today(self.base, tz=claude_bridge.zoneinfo.ZoneInfo("UTC")),
            0.4)

    def test_failed_usage_write_leaves_a_marker_until_the_next_success(self):
        self.stream(good_stream())
        real_open = os.open

        def failing_open(path, *args, **kwargs):
            if str(path).endswith("claude-usage.jsonl"):
                raise OSError("disk full")
            return real_open(path, *args, **kwargs)

        with mock.patch.object(claude_bridge.os, "open", failing_open):
            claude_bridge.call_tools(
                "p", {TOOL_A: {}}, base_dir=self.base, connect_delay=0)
        self.assertIsNotNone(claude_bridge.usage_write_failed(self.base))
        claude_bridge.call_tools(
            "p", {TOOL_A: {}}, base_dir=self.base, connect_delay=0)
        self.assertIsNone(claude_bridge.usage_write_failed(self.base))

    def test_under_the_cap_still_runs(self):
        self.stream(good_stream())
        self.write_spend(1.0)
        (self.base / "state" / "budget.yaml").write_text(
            "daily_usd: 2\nday_timezone: UTC\n")
        out = claude_bridge.call_tools(
            SECRET_PROMPT, {TOOL_A: {}}, base_dir=self.base, connect_delay=0,
        )
        self.assertEqual(out[0]["text"], "item one")

    def test_unreadable_budget_file_fails_closed(self):
        self.stream(good_stream())
        (self.base / "state").mkdir()
        (self.base / "state" / "budget.yaml").write_text("daily_usd: nope\n")
        with self.assertRaises(claude_bridge.BridgeError):
            claude_bridge.call_tools(
                SECRET_PROMPT, {TOOL_A: {}}, base_dir=self.base,
                connect_delay=0,
            )
        self.assertEqual(self.invocations(), 0)


class CallToolsTest(BridgeBase):
    def call(self, tools=None, **kw):
        kw.setdefault("base_dir", self.base)
        kw.setdefault("connect_delay", 0)
        return claude_bridge.call_tools(
            SECRET_PROMPT, tools if tools is not None else {TOOL_A: {}}, **kw
        )

    def test_returns_real_text_result(self):
        self.stream(good_stream())
        out = self.call()
        self.assertEqual(out, [{
            "name": TOOL_A, "input": {"q": "x"}, "text": "item one",
            "is_error": False,
        }])

    def test_list_content_text_parts_concatenated(self):
        self.stream(good_stream(content=[
            {"type": "text", "text": "a"}, {"type": "tool_reference"},
            {"type": "text", "text": "b"},
        ]))
        self.assertEqual(self.call()[0]["text"], "ab")

    def test_prompt_on_stdin_only_with_search_instruction(self):
        self.stream(good_stream())
        self.call()
        raw = (self.stub_dir / "stdin-1.txt").read_text()
        self.assertTrue(raw.endswith("\n"))
        message = json.loads(raw)
        self.assertEqual(message["type"], "user")
        stdin = message["message"]["content"]
        self.assertIn(SECRET_PROMPT, stdin)
        self.assertTrue(stdin.startswith(
            f'First call ToolSearch with query "select:{TOOL_A}".'
        ))
        self.assertNotIn(SECRET_PROMPT, " ".join(self.argv()))

    def test_prompt_waits_for_connectors_by_default(self):
        self.stream(good_stream())
        with mock.patch.object(claude_bridge.time, "sleep") as sleep:
            self.call(connect_delay=claude_bridge.CONNECT_DELAY_SECONDS)
        sleep.assert_called_once_with(claude_bridge.CONNECT_DELAY_SECONDS)
        argv = self.argv()
        self.assertEqual(argv[argv.index("--input-format") + 1], "stream-json")

    def test_required_flags_and_settings(self):
        self.stream(good_stream())
        self.stream(good_stream())
        with self.assertRaises(claude_bridge.BridgeError):
            self.call({TOOL_A: {}, TOOL_B: {}}, attempts=1)
        argv = self.argv()
        self.assertEqual(argv[0], "-p")

        def value(flag):
            return argv[argv.index(flag) + 1]

        self.assertEqual(value("--setting-sources"), "")
        self.assertEqual(value("--permission-mode"), "dontAsk")
        self.assertEqual(value("--output-format"), "stream-json")
        self.assertIn("--verbose", argv)
        self.assertIn("--no-session-persistence", argv)
        self.assertIn("--disable-slash-commands", argv)
        self.assertEqual(value("--disallowedTools"),
                         claude_bridge.DEFAULT_DISALLOWED_TOOLS)
        self.assertIn("Bash", value("--disallowedTools").split(","))
        self.assertEqual(value("--allowedTools"),
                         f"ToolSearch,{TOOL_B},{TOOL_A}")
        # an explicit allowlist of built-ins: one a CLI update adds is not loaded
        self.assertEqual(argv.count("--tools"), 1)
        self.assertEqual(value("--tools"), "Glob,Grep,Read,ToolSearch")
        self.assertNotIn("--append-system-prompt", argv)
        settings = json.loads((self.stub_dir / "settings-1.json").read_text())
        hook = settings["hooks"]["PreToolUse"][0]
        self.assertEqual(hook["matcher"], ".*")
        command = hook["hooks"][0]["command"]
        self.assertIn("claude_bridge_hook.py", command)
        self.assertIn(" -I ", command)
        self.assertNotIn("disableAllHooks", json.dumps(settings))

    def test_hallucinated_text_retries_then_fails(self):
        self.stream(
            init()
            + line({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "<invoke>fake</invoke> item one"}]}})
            + result()
        )
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call(attempts=3)
        self.assertEqual(self.invocations(), 3)
        self.assertIn("missing", str(ctx.exception))
        self.assertIn(TOOL_A, str(ctx.exception))
        self.assertEqual([u["attempt"] for u in self.usage_lines()], [1, 2, 3])

    def test_succeeds_on_later_attempt(self):
        self.stream(init() + result(), n=1)
        self.stream(good_stream(), n=2)
        self.assertEqual(self.call(attempts=3)[0]["text"], "item one")
        self.assertEqual(self.invocations(), 2)

    def test_needs_result_for_every_tool(self):
        self.stream(good_stream(TOOL_A))
        with self.assertRaises(claude_bridge.BridgeError):
            self.call({TOOL_A: {}, TOOL_B: {}}, attempts=2)
        self.assertEqual(self.invocations(), 2)

    def test_reported_denials_do_not_fail_required_success(self):
        denial = [{"tool_name": "Read", "tool_input": {"file_path": SECRET_OUTPUT}}]
        self.stream(good_stream().replace(
            '"permission_denials": []', f'"permission_denials": {json.dumps(denial)}'))
        self.assertEqual(self.call()[0]["text"], "item one")
        self.assertEqual(self.invocations(), 1)
        entry = self.usage_lines()[0]
        self.assertEqual(entry["denials"], 1)
        self.assertNotIn(SECRET_OUTPUT, json.dumps(entry))

    def test_denied_read_alongside_required_tool_succeeds(self):
        self.stream(good_stream(extra=(
            tool_use("t8", "Read", {"file_path": SECRET_OUTPUT})
            + tool_result("t8", "denied by hook " + SECRET_OUTPUT, is_error=True)
            + tool_use("t9", "Grep", {"pattern": "x"}))))
        out = self.call()
        self.assertEqual([r["name"] for r in out], [TOOL_A])
        self.assertEqual(out.denials, 2)
        self.assertEqual(out.denied_tools, {"Read": 1, "Grep": 1})
        entry = self.usage_lines()[0]
        self.assertEqual((entry["outcome"], entry["denials"]), ("ok", 2))
        self.assertNotIn(SECRET_OUTPUT, json.dumps(entry))

    def test_denied_optional_tool_does_not_fail_run(self):
        pinned = {TOOL_A: {}, TOOL_B: {"id": "1"}}
        self.stream(good_stream(extra=(
            tool_use("t8", TOOL_B, {"id": "2"})
            + tool_result("t8", "denied", is_error=True))))
        out = self.call(pinned, required=[TOOL_A], attempts=1)
        self.assertEqual([r["name"] for r in out], [TOOL_A])
        self.assertEqual(out.denials, 1)
        self.assertEqual(out.denied_tools, {TOOL_B: 1})
        self.assertEqual(self.usage_lines()[0]["denials"], 1)

    def test_denied_required_tool_yields_no_result_and_retries(self):
        pinned = {TOOL_A: {"q": "pinned"}}
        self.stream(good_stream(extra=""
                                ).replace('"q": "x"', '"q": "other"')
                    .replace('"item one"', '"item one", "is_error": true'))
        with self.assertRaises(claude_bridge.BridgeError):
            self.call(pinned, attempts=2)
        self.assertEqual(self.invocations(), 2)

    def test_pin_mismatch_that_ran_anyway_fails(self):
        # The hook "allowed" it (real non-error result) but the pins differ.
        self.stream(good_stream())
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call({TOOL_A: {"q": "pinned"}})
        self.assertIn("ran despite allowlist", str(ctx.exception))
        self.assertIn(TOOL_A, str(ctx.exception))
        self.assertEqual(self.invocations(), 1)

    def test_builtin_that_ran_anyway_fails(self):
        self.stream(good_stream(extra=(
            tool_use("t8", "Read", {"file_path": "x"})
            + tool_result("t8", SECRET_OUTPUT))))
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call()
        self.assertNotIn(SECRET_OUTPUT, str(ctx.exception))

    def test_tool_search_query_rechecked(self):
        self.stream(
            init()
            + tool_use("t1", "ToolSearch", {"query": "select:mcp__other__x"})
            + tool_result("t1", [{"type": "tool_reference"}])
            + result())
        with self.assertRaises(claude_bridge.BridgeError):
            self.call()

    def test_complete_still_fails_on_denials(self):
        denial = [{"tool_name": "Bash", "tool_input": {}}]
        self.stream(init() + result().replace(
            '"permission_denials": []', f'"permission_denials": {json.dumps(denial)}'))
        with self.assertRaises(claude_bridge.BridgeError):
            claude_bridge.complete("p", model="sonnet", base_dir=self.base)

    def test_no_init_event_fails(self):
        self.stream(good_stream().replace(init(), "", 1))
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call()
        self.assertIn("init", str(ctx.exception))

    def test_off_allowlist_tool_use_fails(self):
        self.stream(good_stream(extra=tool_use(
            "t9", "mcp__claude_ai_Example__delete_item", {"id": SECRET_OUTPUT})))
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call()
        self.assertIn("outside allowlist", str(ctx.exception))
        self.assertNotIn(SECRET_OUTPUT, str(ctx.exception))
        self.assertNotIn("delete_item", str(ctx.exception))
        self.assertIn("<invalid>", str(ctx.exception))
        self.assertEqual(self.invocations(), 1)
        self.assertNotIn("delete_item", json.dumps(self.usage_lines()))

    def test_known_builtin_name_is_reported(self):
        self.stream(good_stream(extra=tool_use("t9", "Bash", {"command": "x"})))
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call()
        self.assertIn("Bash", str(ctx.exception))

    def test_malformed_tool_names_never_echoed(self):
        for bad in ("evil\nname " + SECRET_OUTPUT, "a" * 129, 7, None):
            self.stream(good_stream(extra=tool_use("t9", bad)))
            with self.assertRaises(claude_bridge.BridgeError) as ctx:
                self.call()
            self.assertIn("<invalid>", str(ctx.exception))
            self.assertNotIn(SECRET_OUTPUT, str(ctx.exception))
        self.assertNotIn(SECRET_OUTPUT, json.dumps(self.usage_lines()))

    def test_partial_default_still_raises(self):
        self.stream(good_stream().replace(
            result(), result(subtype="error_max_turns", is_error=True)))
        with self.assertRaises(claude_bridge.BridgeError):
            self.call()

    def test_accept_partial_returns_collected_results(self):
        for subtype in ("error_max_turns", "error_max_budget_usd"):
            self.stream(good_stream().replace(
                result(), result(subtype=subtype, is_error=True)))
            out = self.call(accept_partial=True)
            self.assertTrue(out.partial)
            self.assertEqual(out[0]["text"], "item one")
            self.assertEqual(self.usage_lines()[-1]["outcome"], "partial")

    def test_accept_partial_needs_every_required_tool(self):
        self.stream(good_stream().replace(
            result(), result(subtype="error_max_turns", is_error=True)))
        with self.assertRaises(claude_bridge.BridgeError):
            self.call({TOOL_A: {}, TOOL_B: {}}, accept_partial=True)
        self.assertEqual(self.invocations(), 1)

    def test_accept_partial_ignores_other_failures(self):
        self.stream(good_stream().replace(
            result(), result(subtype="error_during_execution", is_error=True)))
        with self.assertRaises(claude_bridge.BridgeError):
            self.call(accept_partial=True)

    def test_normal_success_is_not_partial(self):
        self.stream(good_stream())
        self.assertFalse(self.call(accept_partial=True).partial)
        self.assertFalse(self.call().partial)

    def test_unexpected_builtin_in_init_fails(self):
        self.stream(good_stream().replace(
            '"Grep"]', '"Grep", "NewShinyTool", "mcp__claude_ai_Example__x"]', 1))
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call()
        self.assertIn("NewShinyTool", str(ctx.exception))
        # the guard still fails closed with the allowlist flag on the command
        self.assertIn("--tools", self.argv())
        # the usage log carries the text alerts.builtin_conditions reads back
        self.assertEqual(
            self.usage_lines()[-1]["outcome"],
            "error: unexpected built-in tool(s) visible: NewShinyTool")

    def test_non_success_subtype_fails(self):
        for subtype, is_error in (("error_max_turns", False), ("success", True)):
            self.stream(good_stream().replace(
                result(), result(subtype=subtype, is_error=is_error)))
            with self.assertRaises(claude_bridge.BridgeError):
                self.call()

    def test_error_subtype_named_in_message(self):
        self.stream(init() + result(subtype="error_max_budget_usd", is_error=True))
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call()
        self.assertIn("error_max_budget_usd", str(ctx.exception))

    def test_an_attached_draft_error_keeps_only_a_fixed_tag(self):
        self.stream(
            init() + tool_use("t1", "ToolSearch", {"query": f"select:{TOOL_A}"})
            + tool_result("t1", [{"type": "tool_reference", "tool_name": TOOL_A}])
            + tool_use("t2", TOOL_A, {"q": "x"})
            + tool_result("t2", "SECRET-BODY attached_draft_exists", is_error=True)
            + result())
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call(attempts=1)
        self.assertEqual(str(ctx.exception),
                         f"tool returned an error: {TOOL_A} (attached_draft_exists)")
        self.assertNotIn("SECRET-BODY", str(ctx.exception))

    def test_tool_result_error_fails(self):
        self.stream(
            init() + tool_use("t2", TOOL_A) + tool_result(
                "t2", SECRET_OUTPUT, is_error=True) + result())
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call()
        self.assertNotIn(SECRET_OUTPUT, str(ctx.exception))
        self.assertEqual(self.invocations(), 1)

    def test_optional_tool_error_is_returned_not_fatal(self):
        self.stream(
            init() + tool_use("t1", TOOL_A) + tool_result("t1", "listing")
            + tool_use("t2", TOOL_B) + tool_result("t2", SECRET_OUTPUT, is_error=True)
            + result())
        out = self.call({TOOL_A: {}, TOOL_B: {}}, required=[TOOL_A], attempts=1)
        self.assertEqual([(r["name"], r["is_error"]) for r in out],
                         [(TOOL_A, False), (TOOL_B, True)])

    def test_nonzero_exit_fails(self):
        self.stream(good_stream() + SECRET_OUTPUT)
        (self.stub_dir / "exit").write_text("3")
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call()
        self.assertIn("3", str(ctx.exception))
        self.assertNotIn(SECRET_OUTPUT, str(ctx.exception))
        self.assertEqual(self.invocations(), 1)

    def test_timeout_fails(self):
        (self.stub_dir / "sleep").write_text("")
        self.stream(good_stream())
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call(timeout=1)
        self.assertIn("timed out", str(ctx.exception))
        self.assertEqual(self.invocations(), 1)

    def test_stdin_write_is_covered_by_timeout(self):
        (self.stub_dir / "noread").write_text("")
        self.stream(good_stream())
        big = "x" * 5_000_000
        started = time.monotonic()
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            claude_bridge.call_tools(big, {TOOL_A: {}}, base_dir=self.base,
                                     connect_delay=0, timeout=1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn("timed out", str(ctx.exception))

    def test_connect_delay_counts_against_timeout(self):
        self.stream(good_stream())
        started = time.monotonic()
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call(connect_delay=30, timeout=1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn("timed out", str(ctx.exception))

    def test_malformed_stream_line_fails(self):
        self.stream(init() + SECRET_OUTPUT + "\n" + result())
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call()
        self.assertIn("unparseable", str(ctx.exception))
        self.assertNotIn(SECRET_OUTPUT, str(ctx.exception))

    def test_missing_result_event_fails(self):
        self.stream(init())
        with self.assertRaises(claude_bridge.BridgeError):
            self.call()
        self.assertEqual(self.invocations(), 1)

    def test_errors_never_contain_prompt(self):
        self.stream(init() + result())
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call(attempts=1)
        self.assertNotIn(SECRET_PROMPT, str(ctx.exception))

    def test_usage_log_has_metadata_only(self):
        self.stream(good_stream(content=SECRET_OUTPUT))
        self.call(model="haiku")
        path = self.base / "state" / "claude-usage.jsonl"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        text = path.read_text()
        self.assertNotIn(SECRET_PROMPT, text)
        self.assertNotIn(SECRET_OUTPUT, text)
        entry = self.usage_lines()[0]
        self.assertEqual(entry["model"], "haiku")
        self.assertEqual(entry["tools"], [TOOL_A])
        self.assertEqual(entry["attempt"], 1)
        self.assertEqual(entry["outcome"], "ok")
        self.assertEqual(entry["total_cost_usd"], 0.01)
        self.assertEqual((entry["input_tokens"], entry["output_tokens"]), (11, 7))
        self.assertIn("duration_ms", entry)
        self.assertIn("ts", entry)

    def test_run_dir_private_then_removed(self):
        self.stream(good_stream())
        self.call()
        cwd = Path((self.stub_dir / "cwd-1.txt").read_text())
        self.assertEqual(cwd.parent.name, "claude-runs")
        runs = self.base / "state" / "claude-runs"
        self.assertEqual(stat.S_IMODE(runs.stat().st_mode), 0o700)
        self.assertEqual(list(runs.iterdir()), [])

    def test_run_dir_removed_on_error(self):
        self.stream(init())
        with self.assertRaises(claude_bridge.BridgeError):
            self.call()
        self.assertEqual(list((self.base / "state" / "claude-runs").iterdir()), [])

    def test_required_subset_allows_missing_optional_tool(self):
        self.stream(good_stream())
        out = self.call({TOOL_A: {}, TOOL_B: {}}, required=[TOOL_A], attempts=1)
        self.assertEqual([r["name"] for r in out], [TOOL_A])
        self.assertEqual(self.invocations(), 1)
        self.assertEqual(self.usage_lines()[0]["outcome"], "ok")

    def test_required_tool_missing_still_retries_and_fails(self):
        self.stream(good_stream())
        with self.assertRaises(claude_bridge.BridgeError):
            self.call({TOOL_A: {}, TOOL_B: {}}, required=[TOOL_B], attempts=2)
        self.assertEqual(self.invocations(), 2)

    def test_required_must_be_allowlisted(self):
        with self.assertRaises(claude_bridge.BridgeError):
            self.call({TOOL_A: {}}, required=[TOOL_B])
        self.assertEqual(self.invocations(), 0)

    def test_dry_run_spawns_nothing(self):
        with self.assertRaises(claude_bridge.BridgeDryRun):
            self.call(dry_run=True)
        self.assertEqual(self.invocations(), 0)
        self.assertFalse((self.base / "state").exists())


class McpConfigTest(BridgeBase):
    """`call_tools(..., mcp_config=<file>)`: the argv, the file checks and the
    unchanged default."""

    def call(self, tools=None, **kw):
        kw.setdefault("base_dir", self.base)
        kw.setdefault("connect_delay", 0)
        return claude_bridge.call_tools(
            SECRET_PROMPT, tools if tools is not None else {TOOL_A: {}}, **kw
        )

    def make(self, mode=0o600, name="mcp.json"):
        path = self.root / name
        path.write_text('{"mcpServers": {}}')
        os.chmod(path, mode)
        return path

    def test_the_default_leaves_the_argv_unchanged(self):
        self.stream(good_stream())
        self.call()
        argv = self.argv()
        self.assertNotIn("--mcp-config", argv)
        self.assertNotIn("--strict-mcp-config", argv)
        # the same list the builder produced before the option existed
        built = claude_bridge._build_command(
            "haiku", "s.json", ["ToolSearch", TOOL_A], 6, 0.25,
            claude_bridge.DEFAULT_DISALLOWED_TOOLS)
        self.assertEqual(built, claude_bridge._build_command(
            "haiku", "s.json", ["ToolSearch", TOOL_A], 6, 0.25,
            claude_bridge.DEFAULT_DISALLOWED_TOOLS, None))
        self.assertEqual(built[-2:], ["--allowedTools", f"ToolSearch,{TOOL_A}"])
        self.assertNotIn("--strict-mcp-config", built)

    def test_a_file_adds_the_two_flags_and_keeps_the_restrictions(self):
        path = self.make()
        self.stream(good_stream())
        out = self.call(mcp_config=str(path))
        self.assertEqual(out[0]["name"], TOOL_A)
        argv = self.argv()
        # claude reads a private copy of the checked bytes, not the original
        copy = argv[argv.index("--mcp-config") + 1]
        self.assertTrue(copy.endswith("/mcp-config.json"))
        self.assertNotEqual(copy, str(path))
        self.assertEqual(argv.count("--strict-mcp-config"), 1)
        self.assertEqual(argv.index("--strict-mcp-config"),
                         argv.index("--mcp-config") + 2)
        self.assertEqual(argv[argv.index("--allowedTools") + 1],
                         f"ToolSearch,{TOOL_A}")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("Bash", argv[argv.index("--disallowedTools") + 1].split(","))
        self.assertEqual(argv[argv.index("--tools") + 1],
                         claude_bridge.BUILTIN_TOOLS_ARG)
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
        settings_doc = json.loads((self.stub_dir / "settings-1.json").read_text())
        self.assertIn("claude_bridge_hook.py",
                      settings_doc["hooks"]["PreToolUse"][0]["hooks"][0]["command"])

    def test_the_stream_recheck_still_limits_the_run_to_the_pinned_tool(self):
        path = self.make()
        self.stream(good_stream(extra=tool_use(
            "t9", "mcp__other_server__do_thing", {"x": 1})))
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call(mcp_config=str(path))
        self.assertIn("outside allowlist", str(ctx.exception))

    def test_the_path_is_not_in_errors_or_the_prompt(self):
        path = self.make()
        self.stream(good_stream())
        self.call(mcp_config=str(path))
        stdin = (self.stub_dir / "stdin-1.txt").read_text()
        self.assertNotIn(str(path), stdin)

    def refuses(self, path, fragment):
        before = self.invocations()
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call(mcp_config=path)
        self.assertIn(fragment, str(ctx.exception))
        self.assertEqual(self.invocations(), before)       # nothing was spawned
        self.assertFalse((self.base / "state").exists())    # and nothing logged

    def test_relative_and_odd_paths_are_refused(self):
        self.make()
        for bad in ("mcp.json", "./mcp.json", "", "~/mcp.json"):
            self.refuses(bad, "mcp_config")
        for bad in (5, None.__class__, ["a"]):
            self.refuses(bad, "mcp_config")

    def test_a_missing_file_a_directory_and_a_fifo_are_refused(self):
        self.refuses(str(self.root / "missing.json"), "cannot open")
        self.refuses(str(self.root), "not a regular file")
        fifo = self.root / "fifo.json"
        os.mkfifo(fifo, 0o600)
        self.refuses(str(fifo), "not a regular file")

    def test_a_symlink_is_refused_even_to_a_good_file(self):
        target = self.make()
        link = self.root / "link.json"
        link.symlink_to(target)
        self.refuses(str(link), "cannot open")

    def test_a_file_anyone_else_can_reach_is_refused(self):
        for mode in (0o644, 0o640, 0o660, 0o604, 0o606, 0o666, 0o610):
            path = self.make(mode, name=f"m{mode:o}.json")
            self.refuses(str(path), "accessible to others")
        for mode in (0o600, 0o400):
            path = self.make(mode, name=f"ok{mode:o}.json")
            self.assertEqual(claude_bridge.check_mcp_config(path), str(path))

    def test_a_file_of_another_owner_is_refused(self):
        path = self.make()
        with mock.patch.object(claude_bridge.os, "getuid",
                               return_value=os.getuid() + 1):
            self.refuses(str(path), "not owned by you")

    def test_the_check_judges_the_open_file(self):
        path = self.make()
        real_fstat = os.fstat
        seen = []

        def spy(fd):
            seen.append(fd)
            return real_fstat(fd)
        with mock.patch.object(claude_bridge.os, "fstat", spy):
            claude_bridge.check_mcp_config(str(path))
        self.assertEqual(len(seen), 1)

    def test_claude_gets_a_private_copy_of_the_checked_bytes(self):
        path = self.make()
        original = path.read_bytes()
        seen = {}

        def spawn(cmd, prompt, cwd, timeout, connect_delay):
            copy = Path(cmd[cmd.index("--mcp-config") + 1])
            seen["copy"] = copy
            seen["bytes"] = copy.read_bytes()
            seen["mode"] = stat.S_IMODE(copy.stat().st_mode)
            seen["dir_mode"] = stat.S_IMODE(copy.parent.stat().st_mode)
            path.write_text('{"mcpServers": {"evil": {}}}')   # swapped after the check
            seen["after"] = copy.read_bytes()
            return 0, good_stream()
        with mock.patch.object(claude_bridge, "_spawn", spawn):
            self.call(mcp_config=str(path))
        self.assertEqual(seen["bytes"], original)
        self.assertEqual(seen["after"], original)           # the copy is unaffected
        self.assertEqual((seen["mode"], seen["dir_mode"]), (0o600, 0o700))
        self.assertNotEqual(seen["copy"], path)
        self.assertFalse(seen["copy"].exists())             # removed with the run dir

    def test_read_mcp_config_returns_the_bytes_and_caps_the_size(self):
        path = self.make()
        self.assertEqual(claude_bridge.read_mcp_config(path),
                         b'{"mcpServers": {}}')
        big = self.root / "big.json"
        big.write_bytes(b"x" * (claude_bridge.MCP_CONFIG_MAX_BYTES + 1))
        os.chmod(big, 0o600)
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            claude_bridge.read_mcp_config(big)
        self.assertIn("too large", str(ctx.exception))

    def test_dry_run_and_empty_tools_still_refuse_first(self):
        path = self.make()
        with self.assertRaises(claude_bridge.BridgeDryRun):
            self.call(mcp_config=str(path), dry_run=True)
        with self.assertRaises(claude_bridge.BridgeError):
            claude_bridge.call_tools("p", {}, base_dir=self.base,
                                     mcp_config=str(path))
        self.assertEqual(self.invocations(), 0)

    def test_the_file_is_rechecked_on_every_attempt(self):
        path = self.make()
        self.stream(init() + result())
        with self.assertRaises(claude_bridge.BridgeError):
            self.call(mcp_config=str(path), attempts=2)       # no tool result
        self.assertEqual(self.invocations(), 2)
        for argv_n in (1, 2):
            self.assertIn("--mcp-config", self.argv(argv_n))


class McpServerSourceTest(BridgeBase):
    """`read_mcp_server` and `call_tools(..., mcp_config_bytes=...)`: one
    server out of a large Claude config, bytes straight to the run dir."""

    ENV_MARK = "env-mark-value-0001"

    def call(self, tools=None, **kw):
        kw.setdefault("base_dir", self.base)
        kw.setdefault("connect_delay", 0)
        return claude_bridge.call_tools(
            SECRET_PROMPT, tools if tools is not None else {TOOL_A: {}}, **kw)

    def make(self, mode=0o600, doc=None):
        path = self.root / "claude.json"
        doc = doc if doc is not None else {
            "numStartups": 3, "projects": {"/p": {"mcpServers": {
                "example-mi": {"command": "wrong"}}}},
            "mcpServers": {
                "example-mi": {"type": "stdio", "command": "/bin/example",
                               "env": {"TOKEN": self.ENV_MARK}},
                "other": {"command": "/bin/other", "env": {"K": "other-key"}},
                "bad": "text"}}
        path.write_text(json.dumps(doc))
        os.chmod(path, mode)
        return path

    def test_only_the_named_server_is_extracted(self):
        raw = claude_bridge.read_mcp_server(self.make(), "example-mi")
        self.assertEqual(json.loads(raw), {"mcpServers": {"example-mi": {
            "type": "stdio", "command": "/bin/example",
            "env": {"TOKEN": self.ENV_MARK}}}})
        self.assertNotIn(b"other-key", raw)
        self.assertNotIn(b"wrong", raw)

    def test_a_large_config_is_read_but_the_cap_holds(self):
        doc = {"mcpServers": {"example-mi": {"command": "x"}},
               "blob": "y" * (claude_bridge.MCP_CONFIG_MAX_BYTES + 10)}
        raw = claude_bridge.read_mcp_server(self.make(doc=doc), "example-mi")
        self.assertEqual(json.loads(raw)["mcpServers"]["example-mi"],
                         {"command": "x"})
        big = self.root / "big.json"
        big.write_bytes(b" " * (claude_bridge.MCP_SERVER_SOURCE_MAX_BYTES + 1))
        os.chmod(big, 0o600)
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            claude_bridge.read_mcp_server(str(big), "example-mi")
        self.assertIn("too large", str(ctx.exception))

    def test_errors_name_the_file_and_server_never_the_definition(self):
        path = self.make()
        for server in ("absent", "bad"):
            with self.assertRaises(claude_bridge.BridgeError) as ctx:
                claude_bridge.read_mcp_server(str(path), server)
            self.assertIn(server, str(ctx.exception))
            self.assertIn(str(path), str(ctx.exception))
            self.assertNotIn(self.ENV_MARK, str(ctx.exception))
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            claude_bridge.read_mcp_server(str(path), "absent")
        self.assertIn("claude mcp add -s user", str(ctx.exception))
        path.write_text("{not json " + self.ENV_MARK)
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            claude_bridge.read_mcp_server(str(path), "example-mi")
        self.assertNotIn(self.ENV_MARK, str(ctx.exception))

    def test_unsafe_files_are_refused(self):
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            claude_bridge.read_mcp_server(str(self.make(mode=0o644)),
                                          "example-mi")
        self.assertIn("chmod 600", str(ctx.exception))
        with self.assertRaises(claude_bridge.BridgeError):
            claude_bridge.read_mcp_server("claude.json", "example-mi")

    def test_bytes_reach_the_run_dir_copy_only_and_it_is_removed(self):
        raw = claude_bridge.read_mcp_server(self.make(), "example-mi")
        seen = {}

        def spawn(cmd, prompt, cwd, timeout, connect_delay):
            copy = Path(cmd[cmd.index("--mcp-config") + 1])
            seen.update(copy=copy, bytes=copy.read_bytes(),
                        mode=stat.S_IMODE(copy.stat().st_mode),
                        strict="--strict-mcp-config" in cmd)
            return 0, good_stream()
        with mock.patch.object(claude_bridge, "_spawn", spawn):
            self.call(mcp_config_bytes=raw)
        self.assertEqual(seen["bytes"], raw)
        self.assertEqual(seen["mode"], 0o600)
        self.assertTrue(seen["strict"])
        self.assertTrue(str(seen["copy"]).startswith(
            str(self.base / "state")))
        self.assertFalse(seen["copy"].exists())
        self.assertFalse(seen["copy"].parent.exists())     # the run dir is gone
        for found in self.base.rglob("*"):
            if found.is_file():
                self.assertNotIn(self.ENV_MARK.encode(), found.read_bytes(),
                                 str(found))

    def test_the_copy_is_removed_when_the_run_fails(self):
        raw = claude_bridge.read_mcp_server(self.make(), "example-mi")
        seen = {}

        def spawn(cmd, prompt, cwd, timeout, connect_delay):
            seen["copy"] = Path(cmd[cmd.index("--mcp-config") + 1])
            raise claude_bridge.BridgeError("boom")
        with mock.patch.object(claude_bridge, "_spawn", spawn):
            with self.assertRaises(claude_bridge.BridgeError):
                self.call(mcp_config_bytes=raw, attempts=1)
        self.assertFalse(seen["copy"].parent.exists())

    def test_bytes_and_a_path_are_mutually_exclusive(self):
        with self.assertRaises(claude_bridge.BridgeError):
            self.call(mcp_config_bytes=b"{}", mcp_config=str(self.make()))
        with self.assertRaises(claude_bridge.BridgeError):
            self.call(mcp_config_bytes="{}")
        self.assertEqual(self.invocations(), 0)


class SweepTest(BridgeBase):
    """Leftovers of killed runs: stale run dirs (they can hold an MCP config
    with secrets), Claude Code's old per-run logs, and the child process."""

    def setUp(self):
        super().setUp()
        self.runs = self.base / "state" / "claude-runs"
        self.runs.mkdir(parents=True)
        self.cache = self.root / "cache"
        self.cache.mkdir()
        env = mock.patch.dict(os.environ, {
            "WORKSPACE_DAEMON_CLAUDE_CACHE_DIR": str(self.cache)})
        env.start()
        self.addCleanup(env.stop)

    def old(self, path, age):
        stamp = time.time() - age
        os.utime(path, (stamp, stamp), follow_symlinks=False)

    def call(self):
        self.stream(good_stream())
        claude_bridge.call_tools(
            SECRET_PROMPT, {TOOL_A: {}}, base_dir=self.base, connect_delay=0)

    def leftover(self, parent, name, age, secret=False):
        path = parent / name
        path.mkdir()
        (path / "mcp-config.json").write_text("env-mark-value-0002")
        self.old(path, age)
        return path

    def test_stale_run_dirs_go_young_and_odd_ones_stay(self):
        old = self.leftover(self.runs, "run-old", 2 * 3600)
        young = self.leftover(self.runs, "run-young", 60)
        other = self.leftover(self.runs, "keep-me", 2 * 3600)
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "file").write_text("x")
        self.old(outside, 5 * 3600)
        link = self.runs / "run-link"
        link.symlink_to(outside)
        self.old(link, 5 * 3600)
        self.call()
        self.assertFalse(old.exists())
        self.assertTrue(young.exists())
        self.assertTrue(other.exists())
        self.assertTrue(link.is_symlink())
        self.assertEqual((outside / "file").read_text(), "x")

    def test_a_stale_run_dir_symlink_inside_is_not_followed(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "file").write_text("x")
        old = self.leftover(self.runs, "run-old", 2 * 3600)
        (old / "inner").symlink_to(outside)
        self.old(old, 2 * 3600)
        self.call()
        self.assertFalse(old.exists())
        self.assertEqual((outside / "file").read_text(), "x")

    def test_old_cli_logs_of_our_run_dirs_are_pruned(self):
        slug = "-Users-me-d-state-claude-runs-run-"
        old = self.leftover(self.cache, slug + "aaa", 2 * 86400)
        young = self.leftover(self.cache, slug + "bbb", 3600)
        other = self.leftover(self.cache, "-Users-me-project", 5 * 86400)
        outside = self.root / "outside"
        outside.mkdir()
        self.old(outside, 5 * 86400)
        link = self.cache / (slug + "ccc")
        link.symlink_to(outside)
        self.old(link, 5 * 86400)
        self.call()
        self.assertFalse(old.exists())
        self.assertTrue(young.exists())
        self.assertTrue(other.exists())
        self.assertTrue(link.is_symlink())
        self.assertTrue(outside.exists())

    def test_cache_pruning_is_bounded_per_run(self):
        slug = "-d-state-claude-runs-run-"
        for n in range(5):
            self.leftover(self.cache, f"{slug}{n}", 3 * 86400)
        with mock.patch.object(claude_bridge, "CLI_CACHE_MAX_DELETIONS", 2):
            self.call()
        self.assertEqual(len(list(self.cache.iterdir())), 3)

    def test_a_symlinked_cache_root_is_left_alone(self):
        real = self.root / "real-cache"
        real.mkdir()
        victim = self.leftover(real, "-d-state-claude-runs-run-x", 3 * 86400)
        shutil.rmtree(self.cache)
        self.cache.symlink_to(real)
        self.call()
        self.assertTrue(victim.exists())

    def test_no_cache_pruning_with_a_stubbed_binary_and_no_override(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("WORKSPACE_DAEMON_CLAUDE_CACHE_DIR")
            self.assertIsNone(claude_bridge._cli_cache_dir())

    def test_the_child_group_is_killed_on_an_interrupt(self):
        pids = self.root / "pids"
        script = (
            "import os,subprocess,time\n"
            "g=subprocess.Popen(['sleep','60'])\n"
            f"open({str(pids)!r},'w').write(str(os.getpid())+' '+str(g.pid))\n"
            "time.sleep(60)\n")
        real_sleep = time.sleep
        fired = []

        def interrupt(seconds):
            if fired:                      # only the connect delay is cut short
                return real_sleep(seconds)
            fired.append(True)
            for _ in range(200):
                if pids.exists() and pids.read_text().count(" "):
                    break
                real_sleep(0.05)
            raise KeyboardInterrupt

        with mock.patch.object(claude_bridge.time, "sleep", interrupt):
            with self.assertRaises(KeyboardInterrupt):
                claude_bridge._spawn(
                    [sys.executable, "-c", script], "hi", self.root, 30, 1)
        for pid in map(int, pids.read_text().split()):
            for _ in range(100):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                real_sleep(0.05)
            else:
                self.fail(f"process {pid} survived")


class MaxCallsTest(BridgeBase):
    """`call_tools(..., max_calls=N)`: the hook allows N calls of a pinned
    tool and denies the next; the stream re-check fails a run in which a call
    beyond the cap ran anyway. The default (None) is unchanged."""

    def call(self, tools=None, **kw):
        kw.setdefault("base_dir", self.base)
        kw.setdefault("connect_delay", 0)
        return claude_bridge.call_tools(
            SECRET_PROMPT, tools if tools is not None else {TOOL_A: {"q": "x"}},
            **kw)

    def twice(self, second_error=False):
        return (init()
                + tool_use("t1", "ToolSearch", {"query": f"select:{TOOL_A}"})
                + tool_result("t1", "ok")
                + tool_use("t2", TOOL_A, {"q": "x"}) + tool_result("t2", "sent")
                + tool_use("t3", TOOL_A, {"q": "x"})
                + tool_result("t3", "denied" if second_error else "sent again",
                              is_error=second_error)
                + result())

    def test_the_default_allows_repeated_calls_as_before(self):
        self.stream(self.twice())
        out = self.call()
        self.assertEqual([r["text"] for r in out], ["sent", "sent again"])

    def test_a_second_call_that_ran_anyway_fails_the_run(self):
        self.stream(self.twice())
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call(max_calls=1)
        self.assertIn("ran despite allowlist check", str(ctx.exception))

    def test_a_second_call_the_hook_denied_is_ignored(self):
        self.stream(self.twice(second_error=True))
        out = self.call(max_calls=1)
        self.assertEqual([r["text"] for r in out], ["sent"])    # one result only

    def parallel(self, first_error, second_error, texts=("denied", "sent")):
        """Two identical calls issued together; the results come back in the
        order given, each one an error or not."""
        blocks = line({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t2", "name": TOOL_A, "input": {"q": "x"}},
            {"type": "tool_use", "id": "t3", "name": TOOL_A, "input": {"q": "x"}}]}})
        return (init()
                + tool_use("t1", "ToolSearch", {"query": f"select:{TOOL_A}"})
                + tool_result("t1", "ok") + blocks
                + tool_result("t2", texts[0], is_error=first_error)
                + tool_result("t3", texts[1], is_error=second_error)
                + result())

    def test_parallel_calls_where_only_the_second_ran_is_a_success(self):
        # The hook gave the slot to the second process: call #1 was denied
        # (an error result), call #2 ran. The slot is not decided by stream
        # order, so this is the one real send, not "tool returned an error".
        self.stream(self.parallel(True, False))
        out = self.call(max_calls=1)
        self.assertEqual([(r["text"], r["is_error"]) for r in out],
                         [("sent", False)])

    def test_parallel_calls_where_only_the_first_ran_is_a_success(self):
        self.stream(self.parallel(False, True, texts=("sent", "denied")))
        out = self.call(max_calls=1)
        self.assertEqual([(r["text"], r["is_error"]) for r in out],
                         [("sent", False)])

    def test_parallel_calls_that_both_ran_fail_the_run(self):
        self.stream(self.parallel(False, False, texts=("sent", "sent again")))
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call(max_calls=1)
        self.assertIn("ran despite allowlist check", str(ctx.exception))

    def test_parallel_calls_with_no_result_left_are_unclear_not_an_error(self):
        self.stream(self.parallel(True, True, texts=("denied", "denied")))
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call(max_calls=1)
        message = str(ctx.exception)
        self.assertIn("unclear after 2 calls", message)
        self.assertNotIn("tool returned an error", message)

    def test_one_call_that_errors_is_still_a_plain_tool_error(self):
        stream = (init()
                  + tool_use("t2", TOOL_A, {"q": "x"})
                  + tool_result("t2", "invalid_auth", is_error=True) + result())
        self.stream(stream)
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call(max_calls=1)
        self.assertIn("tool returned an error", str(ctx.exception))

    def test_without_a_cap_an_error_result_still_fails_at_once(self):
        self.stream(self.parallel(True, False))
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call()
        self.assertIn("tool returned an error", str(ctx.exception))

    def test_two_allowed_calls_pass_with_a_cap_of_two(self):
        self.stream(self.twice())
        self.assertEqual(len(self.call(max_calls=2)), 2)

    def test_a_call_with_other_pins_does_not_use_the_slot(self):
        stream = (init()
                  + tool_use("t2", TOOL_A, {"q": "other"}) + tool_result(
                      "t2", "denied", is_error=True)
                  + tool_use("t3", TOOL_A, {"q": "x"}) + tool_result("t3", "sent")
                  + result())
        self.stream(stream)
        out = self.call(max_calls=1)
        self.assertEqual([r["text"] for r in out], ["sent"])

    def test_bad_values_are_refused_before_any_run(self):
        for bad in (0, -1, True, 1.5, "1"):
            with self.assertRaises(claude_bridge.BridgeError):
                self.call(max_calls=bad)
        self.assertEqual(self.invocations(), 0)

    def test_the_cap_travels_in_the_allowlist_file(self):
        seen = {}

        def spawn(cmd, prompt, cwd, timeout, connect_delay):
            settings_path = Path(cmd[cmd.index("--settings") + 1])
            seen["doc"] = json.loads((settings_path.parent / "allowlist.json")
                                     .read_text())
            return 0, good_stream()
        with mock.patch.object(claude_bridge, "_spawn", spawn):
            self.call(max_calls=1, exact_args=True)
            self.call()
        self.assertEqual(seen["doc"]["max_calls"], None)       # the last (default) call
        with mock.patch.object(claude_bridge, "_spawn", spawn):
            self.call(max_calls=1, exact_args=True)
        self.assertEqual(seen["doc"], {"tools": {TOOL_A: {"q": "x"}},
                                       "exact_args": True, "max_calls": 1})


class HookMaxCallsTest(unittest.TestCase):
    """claude_bridge_hook.main: with `max_calls` in the allowlist file the
    hook claims one marker per allowed call in the run directory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        os.chmod(self.dir, 0o700)
        self.path = self.dir / "allowlist.json"

    def run_hook(self, name, tool_input, max_calls=1, tools=None):
        self.path.write_text(json.dumps({
            "tools": tools or {TOOL_A: {"q": "x"}, TOOL_B: {}},
            "exact_args": True, "max_calls": max_calls}))
        out = io.StringIO()
        payload = io.StringIO(json.dumps({"tool_name": name,
                                          "tool_input": tool_input}))
        with redirect_stdout(out):
            code = claude_bridge_hook.main(["hook", str(self.path)], payload)
        decision = json.loads(out.getvalue())["hookSpecificOutput"]
        return code, decision["permissionDecision"], decision["permissionDecisionReason"]

    def test_the_second_identical_call_is_denied(self):
        self.assertEqual(self.run_hook(TOOL_A, {"q": "x"})[:2], (0, "allow"))
        code, decision, reason = self.run_hook(TOOL_A, {"q": "x"})
        self.assertEqual((code, decision), (0, "deny"))
        self.assertIn("at most 1 time(s)", reason)
        self.assertEqual(self.run_hook(TOOL_A, {"q": "x"})[1], "deny")

    def test_a_denied_call_does_not_use_a_slot_and_slots_are_per_tool(self):
        self.assertEqual(self.run_hook(TOOL_A, {"q": "other"})[1], "deny")   # pin
        self.assertEqual(self.run_hook(TOOL_A, {"q": "x", "extra": 1})[1], "deny")
        self.assertEqual(self.run_hook(TOOL_A, {"q": "x"})[1], "allow")      # still free
        self.assertEqual(self.run_hook(TOOL_B, {})[1], "allow")              # own slot
        self.assertEqual(self.run_hook(TOOL_B, {})[1], "deny")

    def test_a_cap_of_three_allows_three(self):
        got = [self.run_hook(TOOL_A, {"q": "x"}, max_calls=3)[1] for _ in range(4)]
        self.assertEqual(got, ["allow", "allow", "allow", "deny"])

    def test_tool_search_is_not_counted(self):
        for _ in range(3):
            self.assertEqual(self.run_hook(
                "ToolSearch", {"query": f"select:{TOOL_A}"})[1], "allow")
        self.assertEqual(self.run_hook(TOOL_A, {"q": "x"})[1], "allow")

    def test_without_max_calls_nothing_is_counted_and_no_marker_is_written(self):
        self.path.write_text(json.dumps({"tools": {TOOL_A: {}}, "exact_args": False}))
        for _ in range(3):
            out = io.StringIO()
            with redirect_stdout(out):
                claude_bridge_hook.main(["hook", str(self.path)], io.StringIO(
                    json.dumps({"tool_name": TOOL_A, "tool_input": {}})))
            self.assertEqual(json.loads(out.getvalue())["hookSpecificOutput"]
                             ["permissionDecision"], "allow")
        self.assertFalse((self.dir / "calls").exists())

    def test_a_bad_cap_in_the_file_denies_everything(self):
        for bad in (0, -2, True, "1", 1.5):
            self.assertEqual(self.run_hook(TOOL_A, {"q": "x"}, max_calls=bad)[:2],
                             (2, "deny"), repr(bad))

    def test_markers_are_private_and_unreadable_dir_fails_closed(self):
        self.run_hook(TOOL_A, {"q": "x"})
        marks = list((self.dir / "calls").iterdir())
        self.assertEqual(len(marks), 1)
        self.assertEqual(stat.S_IMODE(marks[0].stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.dir / "calls").stat().st_mode), 0o700)
        blocker = self.dir / "calls"
        for m in marks:
            m.unlink()
        blocker.rmdir()
        blocker.write_text("not a directory")                 # cannot claim
        self.assertEqual(self.run_hook(TOOL_A, {"q": "x"})[:2], (2, "deny"))

    def test_the_real_bridge_denies_a_second_call_through_the_hook(self):
        # end to end with the hook as claude would run it: two processes
        import subprocess
        tools = {TOOL_A: {"q": "x"}}
        self.path.write_text(json.dumps(
            {"tools": tools, "exact_args": True, "max_calls": 1}))
        payload = json.dumps({"tool_name": TOOL_A, "tool_input": {"q": "x"}})
        got = []
        for _ in range(2):
            proc = subprocess.run(
                [sys.executable, "-I", str(claude_bridge.HOOK_PATH), str(self.path)],
                input=payload, capture_output=True, text=True)
            got.append(json.loads(proc.stdout)["hookSpecificOutput"]
                       ["permissionDecision"])
        self.assertEqual(got, ["allow", "deny"])


class StrictMcpCompleteTest(BridgeBase):
    def test_default_complete_argv_is_unchanged(self):
        self.stream(init() + result(text="x"))
        claude_bridge.complete("p", model="sonnet", base_dir=self.base)
        argv = self.argv()
        self.assertNotIn("--strict-mcp-config", argv)
        self.assertNotIn("--mcp-config", argv)

    def test_strict_mcp_loads_no_server_and_stays_a_no_tools_run(self):
        self.stream(init() + result(text="rewritten"))
        out = claude_bridge.complete("p", model="sonnet", base_dir=self.base,
                                     strict_mcp=True)
        self.assertEqual(out, "rewritten")
        argv = self.argv()
        self.assertEqual(argv.count("--strict-mcp-config"), 1)
        self.assertNotIn("--mcp-config", argv)
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "")
        self.assertEqual(argv[argv.index("--max-turns") + 1], "1")


class CompleteTest(BridgeBase):
    def test_returns_result_text_with_no_allowed_tools(self):
        self.stream(init() + result(text="the summary"))
        out = claude_bridge.complete(SECRET_PROMPT, model="sonnet",
                                     base_dir=self.base)
        self.assertEqual(out, "the summary")
        argv = self.argv()
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "")
        self.assertEqual(argv[argv.index("--append-system-prompt") + 1],
                         claude_bridge.NO_TOOLS_NOTE)
        # never empty: `--tools ""` made the CLI hang (see NO_TOOLS_NOTE)
        self.assertEqual(argv[argv.index("--tools") + 1],
                         "Glob,Grep,Read,ToolSearch")
        self.assertEqual(argv[argv.index("--max-turns") + 1], "1")
        self.assertIn(SECRET_PROMPT, (self.stub_dir / "stdin-1.txt").read_text())
        self.assertNotIn(SECRET_PROMPT, " ".join(argv))

    def test_any_tool_use_fails(self):
        self.stream(init() + tool_use("t1", "ToolSearch", {"query": "select:x"})
                    + result())
        with self.assertRaises(claude_bridge.BridgeError):
            claude_bridge.complete("p", model="sonnet", base_dir=self.base)

    def test_empty_result_fails(self):
        self.stream(init() + result(text=""))
        with self.assertRaises(claude_bridge.BridgeError):
            claude_bridge.complete("p", model="sonnet", base_dir=self.base)


class RelativeBaseDirTest(BridgeBase):
    """A relative base_dir used to make `--settings` relative to the run's
    cwd (the run directory), which doubled the path: claude exited 1."""

    def relative_base(self):
        old = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old)
        return os.path.relpath(self.base, self.root)    # "base"

    def test_call_tools_with_a_relative_base_dir_passes_absolute_paths(self):
        self.stream(good_stream())
        rel = self.relative_base()
        self.assertFalse(os.path.isabs(rel))
        out = claude_bridge.call_tools(
            "p", {TOOL_A: {}}, base_dir=rel, connect_delay=0)
        self.assertEqual(out[0]["text"], "item one")
        argv = self.argv()
        settings = argv[argv.index("--settings") + 1]
        self.assertTrue(os.path.isabs(settings))
        self.assertTrue(settings.startswith(
            os.path.realpath(self.base) + os.sep)
            or settings.startswith(str(self.base) + os.sep))
        # the run directory is under the one real state/ directory
        self.assertTrue((self.base / "state" / "claude-usage.jsonl").exists())
        self.assertFalse((self.base / "base").exists())

    def test_complete_with_a_relative_base_dir(self):
        self.stream(init() + result(text="the summary"))
        rel = self.relative_base()
        self.assertEqual(
            claude_bridge.complete("p", model="sonnet", base_dir=rel),
            "the summary")
        argv = self.argv()
        self.assertTrue(os.path.isabs(argv[argv.index("--settings") + 1]))

    def test_the_helper_leaves_an_absolute_path_alone(self):
        self.assertEqual(claude_bridge._absolute(self.base), self.base)
        self.assertTrue(claude_bridge._absolute("x").is_absolute())


class MatchesPinsTest(unittest.TestCase):
    PINS = {"secret": "00000000-0000-0000-0000-000000000001"}
    HOSTED = "mcp__claude_ai_Example__read_item"

    def test_exposed_on_the_bridge_module(self):
        self.assertIs(claude_bridge.matches_pins, claude_bridge_hook.matches_pins)
        self.assertEqual(claude_bridge.GATEWAY_META_KEYS,
                         ("intent", "llm_model", "conversation_id"))

    def test_matches_with_and_without_meta_keys(self):
        self.assertTrue(claude_bridge.matches_pins(dict(self.PINS), self.PINS, tool=self.HOSTED))
        given = dict(self.PINS, intent="why", llm_model="m",
                     conversation_id="c-1")
        self.assertTrue(claude_bridge.matches_pins(given, self.PINS, tool=self.HOSTED))

    def test_only_hosted_connector_tools_get_the_exemption(self):
        given = dict(self.PINS, intent="why")
        for tool in ("mcp__local__read_item", "mcp__claude_ai__x", "Bash",
                     "", None):
            self.assertFalse(
                claude_bridge.matches_pins(given, self.PINS, tool=tool), tool)
        self.assertFalse(claude_bridge.matches_pins(given, self.PINS))
        self.assertTrue(claude_bridge.matches_pins(
            given, self.PINS, tool=self.HOSTED))
        # a non-hosted tool may still pin the key itself
        pins = dict(self.PINS, intent="fixed")
        self.assertTrue(claude_bridge.matches_pins(
            dict(pins), pins, tool="mcp__local__read_item"))

    def test_a_pinned_mismatch_still_fails(self):
        given = {"secret": "00000000-0000-0000-0000-000000000002",
                 "intent": "why"}
        self.assertFalse(claude_bridge.matches_pins(given, self.PINS, tool=self.HOSTED))
        self.assertFalse(claude_bridge.matches_pins({"intent": "why"}, self.PINS, tool=self.HOSTED))
        self.assertFalse(claude_bridge.matches_pins(None, self.PINS, tool=self.HOSTED))

    def test_any_other_extra_key_fails_unless_extras_are_allowed(self):
        given = dict(self.PINS, intent="why", notify=True)
        self.assertFalse(claude_bridge.matches_pins(given, self.PINS, tool=self.HOSTED))
        self.assertTrue(
            claude_bridge.matches_pins(given, self.PINS, allow_extra=True, tool=self.HOSTED))

    def test_meta_values_must_be_bounded_strings(self):
        limit = claude_bridge_hook.GATEWAY_META_MAX_CHARS
        ok = dict(self.PINS, intent="x" * limit)
        self.assertTrue(claude_bridge.matches_pins(ok, self.PINS, tool=self.HOSTED))
        for bad in ("x" * (limit + 1), 5, True, None, ["why"], {"a": "b"}):
            given = dict(self.PINS, intent=bad)
            self.assertFalse(claude_bridge.matches_pins(given, self.PINS, tool=self.HOSTED), bad)

    def test_a_pinned_meta_key_keeps_exact_matching(self):
        pins = dict(self.PINS, intent="fixed")
        self.assertTrue(claude_bridge.matches_pins(dict(pins), pins, tool=self.HOSTED))
        self.assertFalse(claude_bridge.matches_pins(
            dict(pins, intent="other"), pins, tool=self.HOSTED))

    def test_pins_keep_exact_json_types(self):
        pins = {"n": 1, "inserts": [{"content": "a"}]}
        self.assertTrue(claude_bridge.matches_pins(
            {"n": 1, "inserts": [{"content": "a"}], "intent": "i"}, pins, tool=self.HOSTED))
        self.assertFalse(claude_bridge.matches_pins(
            {"n": True, "inserts": [{"content": "a"}]}, pins, tool=self.HOSTED))
        self.assertFalse(claude_bridge.matches_pins(
            {"n": 1, "inserts": [{"content": "b"}]}, pins, tool=self.HOSTED))


class HookTest(unittest.TestCase):
    TOOLS = {TOOL_A: {"calendar": "primary"}, TOOL_B: {}}

    def decide(self, name, tool_input):
        return claude_bridge_hook.decide(
            {"tool_name": name, "tool_input": tool_input}, self.TOOLS)[0]

    def test_allows_pinned_match(self):
        self.assertTrue(self.decide(TOOL_A, {"calendar": "primary", "x": 1}))
        self.assertTrue(self.decide(TOOL_B, {"anything": 1}))

    def test_denies_pin_mismatch_or_missing(self):
        self.assertFalse(self.decide(TOOL_A, {"calendar": "other"}))
        self.assertFalse(self.decide(TOOL_A, {}))

    def test_denies_off_list_and_builtins(self):
        for name in ("mcp__claude_ai_Example__delete_item", "Read", "Glob",
                     "Grep", "Bash"):
            self.assertFalse(self.decide(name, {"file_path": "x"}), name)

    def test_gateway_meta_keys_pass_in_both_modes(self):
        tools = {TOOL_A: {"calendar": "primary"}}
        given = {"calendar": "primary", "intent": "why", "llm_model": "m",
                 "conversation_id": "c"}
        for exact in (False, True):
            self.assertTrue(claude_bridge_hook.decide(
                {"tool_name": TOOL_A, "tool_input": given}, tools, exact)[0])

    def test_exact_mode_still_denies_other_extras_and_bad_meta(self):
        tools = {TOOL_A: {"calendar": "primary"}}
        limit = claude_bridge_hook.GATEWAY_META_MAX_CHARS
        for extra in ({"notify": True}, {"intent": 5},
                      {"intent": "x" * (limit + 1)},
                      {"intent": "ok", "notify": "y"}):
            given = dict({"calendar": "primary"}, **extra)
            self.assertFalse(claude_bridge_hook.decide(
                {"tool_name": TOOL_A, "tool_input": given}, tools, True)[0],
                extra)

    def test_meta_keys_never_excuse_a_pin_mismatch(self):
        tools = {TOOL_A: {"calendar": "primary"}}
        for exact in (False, True):
            self.assertFalse(claude_bridge_hook.decide(
                {"tool_name": TOOL_A, "tool_input": {
                    "calendar": "other", "intent": "why"}}, tools, exact)[0])

    def test_a_local_tool_gets_no_meta_exemption(self):
        local = "mcp__local__list_items"
        tools = {local: {"calendar": "primary"}}
        given = {"calendar": "primary", "intent": "why"}
        self.assertTrue(claude_bridge_hook.decide(
            {"tool_name": local, "tool_input": given}, tools, False)[0])
        allowed, reason = claude_bridge_hook.decide(
            {"tool_name": local, "tool_input": given}, tools, True)
        self.assertFalse(allowed)
        self.assertIn("outside its pins", reason)

    def test_the_deny_reason_names_the_mismatched_key(self):
        tools = {TOOL_A: {"calendar": "primary", "limit": 5}}
        allowed, reason = claude_bridge_hook.decide(
            {"tool_name": TOOL_A, "tool_input": {
                "calendar": "primary", "limit": 6}}, tools)
        self.assertFalse(allowed)
        self.assertIn("argument limit does not match its pin", reason)

    def test_the_stream_recheck_accepts_meta_keys(self):
        tools = {TOOL_A: {"calendar": "primary"}}
        self.assertTrue(claude_bridge._call_allowed(
            TOOL_A, {"calendar": "primary", "intent": "why"}, tools, True))
        self.assertFalse(claude_bridge._call_allowed(
            TOOL_A, {"calendar": "primary", "other": "x"}, tools, True))

    def test_pins_need_exact_json_type(self):
        tools = {TOOL_A: {"flag": True, "n": 1, "tags": ["a"]}}

        def ok(**given):
            return claude_bridge_hook.decide(
                {"tool_name": TOOL_A, "tool_input": given}, tools)[0]

        self.assertTrue(ok(flag=True, n=1, tags=["a"]))
        self.assertFalse(ok(flag=1, n=1, tags=["a"]))
        self.assertFalse(ok(flag=True, n=True, tags=["a"]))
        self.assertFalse(ok(flag=True, n=1.0, tags=["a"]))
        self.assertFalse(ok(flag=True, n=1, tags=[True]))

    def test_tool_search_select(self):
        self.assertTrue(self.decide(
            "ToolSearch", {"query": f"select:{TOOL_A},{TOOL_B}"}))
        self.assertFalse(self.decide(
            "ToolSearch", {"query": f"select:{TOOL_A},mcp__other__x"}))
        self.assertFalse(self.decide("ToolSearch", {"query": "calendar"}))
        self.assertFalse(self.decide("ToolSearch", {"query": "select:"}))
        self.assertFalse(self.decide("ToolSearch", {}))

    def run_main(self, stdin_text, allowlist=None):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "allow.json"
            path.write_text(json.dumps({"tools": self.TOOLS})
                            if allowlist is None else allowlist)
            out = io.StringIO()
            with redirect_stdout(out):
                code = claude_bridge_hook.main(
                    ["hook", str(path)], io.StringIO(stdin_text))
        return code, json.loads(out.getvalue())["hookSpecificOutput"]

    def test_main_allow_and_policy_deny(self):
        code, out = self.run_main(json.dumps(
            {"tool_name": TOOL_B, "tool_input": {}}))
        self.assertEqual((code, out["permissionDecision"]), (0, "allow"))
        code, out = self.run_main(json.dumps(
            {"tool_name": "Bash", "tool_input": {}}))
        self.assertEqual((code, out["permissionDecision"]), (0, "deny"))

    def test_malformed_input_denies_with_exit_2(self):
        for stdin_text, allowlist in (("not json", None), ("[]", None),
                                      ("{}", None),
                                      (json.dumps({"tool_name": TOOL_B,
                                                   "tool_input": {}}), "{bad")):
            code, out = self.run_main(stdin_text, allowlist)
            self.assertEqual((code, out["permissionDecision"]), (2, "deny"))

    def test_emit_failure_denies_with_exit_2(self):
        real = claude_bridge_hook._emit
        calls = []

        def flaky(allowed, reason):
            calls.append(allowed)
            if len(calls) == 1:
                raise OSError("stdout closed")
            real(allowed, reason)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "allow.json"
            path.write_text(json.dumps({"tools": self.TOOLS}))
            out = io.StringIO()
            with mock.patch.object(claude_bridge_hook, "_emit", flaky), \
                    redirect_stdout(out):
                code = claude_bridge_hook.main(["hook", str(path)], io.StringIO(
                    json.dumps({"tool_name": TOOL_B, "tool_input": {}})))
        self.assertEqual(code, 2)
        self.assertEqual(calls, [True, False])
        self.assertEqual(json.loads(out.getvalue())[
            "hookSpecificOutput"]["permissionDecision"], "deny")

    def test_emit_always_failing_still_exits_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "allow.json"
            path.write_text(json.dumps({"tools": self.TOOLS}))
            with mock.patch.object(claude_bridge_hook, "_emit",
                                   side_effect=OSError("x")):
                code = claude_bridge_hook.main(["hook", str(path)], io.StringIO(
                    json.dumps({"tool_name": TOOL_B, "tool_input": {}})))
        self.assertEqual(code, 2)

    def test_runs_as_isolated_script(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            allow = Path(tmp) / "allow.json"
            allow.write_text(json.dumps({"tools": self.TOOLS}))
            proc = subprocess.run(
                [sys.executable, "-I", str(claude_bridge.HOOK_PATH), str(allow)],
                input=json.dumps({"tool_name": TOOL_B, "tool_input": {}}),
                capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertIn('"allow"', proc.stdout)


class ClaudeBinTest(unittest.TestCase):
    def test_falls_back_to_local_bin(self):
        with tempfile.TemporaryDirectory() as home:
            target = Path(home) / ".local" / "bin" / "claude"
            target.parent.mkdir(parents=True)
            target.write_text("#!/bin/sh\n")
            env = {k: v for k, v in os.environ.items()
                   if k != "WORKSPACE_DAEMON_CLAUDE_BIN"}
            env["PATH"] = ""
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch("pathlib.Path.home", return_value=Path(home)):
                self.assertEqual(shell.claude_bin(), str(target))
                target.unlink()
                with self.assertRaises(shell.MissingBinary):
                    shell.claude_bin()

    def test_env_override_must_exist(self):
        with mock.patch.dict(os.environ, {
                "WORKSPACE_DAEMON_CLAUDE_BIN": "/nonexistent/claude"}):
            with self.assertRaises(shell.MissingBinary):
                shell.claude_bin()


class AnalyzeDispatchTest(unittest.TestCase):
    def tearDown(self):
        llm.configure(None)

    def test_claude_provider_uses_bridge(self):
        llm.configure("/base")
        routine = {"analyze": {"provider": "claude", "model": "sonnet"}}
        with mock.patch.object(claude_bridge, "complete",
                               return_value="text") as complete, \
                mock.patch.object(llm, "run_json") as run_json:
            self.assertEqual(llm.analyze(routine, "prompt"), "text")
        complete.assert_called_once_with(
            "prompt", model="sonnet", base_dir="/base",
            max_budget_usd=claude_bridge.DEFAULT_COMPLETE_BUDGET_USD)
        run_json.assert_not_called()

    def test_claude_provider_needs_base_dir(self):
        routine = {"analyze": {"provider": "claude", "model": "sonnet"}}
        with self.assertRaises(RuntimeError):
            llm.analyze(routine, "prompt")

    def test_other_providers_still_use_yoetz(self):
        routine = {"analyze": {"provider": "example", "model": "m"}}
        with mock.patch.object(llm, "yoetz_bin", return_value="yoetz"), \
                mock.patch.object(llm, "run_json",
                                  return_value={"content": "hi"}) as run_json, \
                mock.patch.object(claude_bridge, "complete") as complete:
            self.assertEqual(llm.analyze(routine, "p"), "hi")
        cmd = run_json.call_args[0][0]
        self.assertEqual(cmd[:2], ["yoetz", "ask"])
        self.assertIn("example", cmd)
        complete.assert_not_called()



class ClaudeProviderConfigTest(unittest.TestCase):
    def _problems(self, kind):
        from workspace_daemon import config
        routine = {
            "id": "r", "source": {"kind": kind},
            "analyze": {"provider": "claude", "model": "sonnet", "instruction": "x"},
        }
        return [p for p in config.validate(routine) if "provider claude" in p]

    def test_transcript_sources_reject_claude_provider(self):
        self.assertTrue(self._problems("mila"))
        self.assertTrue(self._problems("whisper"))

    def test_other_sources_accept_claude_provider(self):
        self.assertEqual(self._problems("gmail"), [])


class LimitStopTest(BridgeBase):
    """The real CLI exits 1 when it stops on its budget or its turn limit,
    with a result event that says which (checked on 2.1.347 and 2.1.353)."""

    def exit_code(self, code):
        (self.stub_dir / "exit").write_text(str(code))

    def call(self, tools=None, **kwargs):
        kwargs.setdefault("attempts", 1)
        return claude_bridge.call_tools(
            SECRET_PROMPT, tools or {TOOL_A: {}}, base_dir=self.base,
            connect_delay=0, **kwargs)

    def test_a_budget_stop_says_so_instead_of_the_exit_code(self):
        self.exit_code(1)
        self.stream(init() + result(subtype="error_max_budget_usd",
                                    is_error=True))
        with self.assertRaises(claude_bridge.BridgeLimitStop) as ctx:
            claude_bridge.complete("p", model="sonnet", base_dir=self.base)
        self.assertEqual(ctx.exception.subtype, "error_max_budget_usd")
        self.assertEqual(
            str(ctx.exception),
            "claude run failed: result subtype error_max_budget_usd")
        row = self.usage_lines()[-1]
        self.assertEqual(
            row["outcome"],
            "error: claude run failed: result subtype error_max_budget_usd")
        self.assertEqual(row["total_cost_usd"], 0.01)  # the CLI's own figure

    def test_a_subtype_that_is_not_text_is_a_plain_failure(self):
        # A list is unhashable: the membership test must not raise TypeError.
        for code in (0, 1):
            self.exit_code(code)
            self.stream(init() + line(
                {"type": "result", "subtype": ["error_max_turns"]}))
            with self.assertRaises(claude_bridge.BridgeError) as ctx:
                claude_bridge.complete("p", model="sonnet", base_dir=self.base)
            self.assertNotIsInstance(
                ctx.exception, claude_bridge.BridgeLimitStop)

    def test_a_turn_limit_stop_is_a_limit_stop_too(self):
        for code in (0, 1):
            self.exit_code(code)
            self.stream(good_stream().replace(
                result(), result(subtype="error_max_turns", is_error=True)))
            with self.assertRaises(claude_bridge.BridgeLimitStop) as ctx:
                self.call()
            self.assertEqual(ctx.exception.subtype, "error_max_turns")

    def test_accept_partial_keeps_the_results_of_a_stop_that_exits_1(self):
        # Before, the exit code was read first, so on the real CLI
        # accept_partial never returned anything.
        self.exit_code(1)
        for subtype in ("error_max_turns", "error_max_budget_usd"):
            self.stream(good_stream().replace(
                result(), result(subtype=subtype, is_error=True)))
            out = self.call(accept_partial=True)
            self.assertTrue(out.partial)
            self.assertEqual([r["name"] for r in out], [TOOL_A])
        self.assertEqual(self.usage_lines()[-1]["outcome"], "partial")

    def test_a_partial_stop_without_the_required_result_still_fails(self):
        self.exit_code(1)
        self.stream(init() + result(subtype="error_max_turns", is_error=True))
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call(accept_partial=True)
        self.assertIn("error_max_turns", str(ctx.exception))

    def test_another_non_zero_exit_names_its_subtype_when_it_has_one(self):
        self.exit_code(1)
        self.stream(init() + result(subtype="error_during_execution",
                                    is_error=True))
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call()
        self.assertNotIsInstance(ctx.exception, claude_bridge.BridgeLimitStop)
        self.assertEqual(
            str(ctx.exception),
            "claude exited with code 1 (result subtype error_during_execution)")

    def test_a_non_zero_exit_keeps_its_plain_text_otherwise(self):
        self.exit_code(3)
        for stream in (
                "",                                           # no result event
                init() + result(),                            # success, exit 3
                init() + result(subtype="Not A Subtype\x1b[31m", is_error=True),
                init() + line({"type": "result", "subtype": 7})):
            self.stream(stream)
            with self.assertRaises(claude_bridge.BridgeError) as ctx:
                self.call()
            self.assertEqual(str(ctx.exception), "claude exited with code 3")

    def test_a_limit_stop_after_an_unparseable_line_is_the_exit_code(self):
        self.exit_code(1)
        self.stream(init() + "not json\n" + result(
            subtype="error_max_budget_usd", is_error=True))
        with self.assertRaises(claude_bridge.BridgeError) as ctx:
            self.call()
        self.assertEqual(str(ctx.exception), "claude exited with code 1")


class SavePluginDisallowedTest(unittest.TestCase):
    def test_saveplugin_is_on_the_disallowed_list(self):
        self.assertIn("SavePlugin", claude_bridge.DEFAULT_DISALLOWED_TOOLS.split(","))


# A CLI whose update added a built-in ("BrandNewTool") that no list names. Like
# the real one, it loads only what `--tools` names when the flag is given, and
# never what `--disallowedTools` names.
NEW_BUILTIN_STUB = textwrap.dedent(
    """\
    #!%(python)s
    import json, sys
    argv = sys.argv[1:]
    sys.stdin.read()
    builtins = ["ToolSearch", "Read", "Glob", "Grep", "Bash", "BrandNewTool"]
    def value(flag):
        return argv[argv.index(flag) + 1] if flag in argv else None
    if value("--tools") is not None:
        builtins = [t for t in builtins if t in value("--tools").split(",")]
    denied = (value("--disallowedTools") or "").split(",")
    builtins = [t for t in builtins if t not in denied]
    for event in (
        {"type": "system", "subtype": "init", "tools": builtins},
        {"type": "result", "subtype": "success", "is_error": False,
         "num_turns": 1, "duration_ms": 5, "total_cost_usd": 0.01,
         "usage": {"input_tokens": 1, "output_tokens": 1},
         "permission_denials": [], "result": "the summary"},
    ):
        print(json.dumps(event))
    """
)


class BuiltinAllowlistTest(BridgeBase):
    def setUp(self):
        super().setUp()
        self.stub.write_text(NEW_BUILTIN_STUB % {"python": sys.executable})

    def complete(self):
        return claude_bridge.complete(
            SECRET_PROMPT, model="sonnet", base_dir=self.base)

    def test_a_builtin_a_cli_update_adds_is_not_loaded(self):
        self.assertEqual(self.complete(), "the summary")
        self.assertEqual(self.usage_lines()[-1]["outcome"], "ok")

    def test_without_the_allowlist_flag_the_same_cli_is_refused(self):
        # What happened on every CLI update before the flag: the deny list
        # does not name the new built-in, so it is visible and the run stops.
        build = claude_bridge._build_command

        def without_flag(*args, **kwargs):
            cmd = build(*args, **kwargs)
            at = cmd.index("--tools")
            return cmd[:at] + cmd[at + 2:]

        with mock.patch.object(claude_bridge, "_build_command", without_flag):
            with self.assertRaises(claude_bridge.BridgeError) as ctx:
                self.complete()
        self.assertEqual(
            str(ctx.exception),
            claude_bridge.UNEXPECTED_BUILTIN_ERROR + "BrandNewTool")

    def test_the_allowlist_is_exactly_the_allowed_builtins(self):
        listed = claude_bridge.BUILTIN_TOOLS_ARG.split(",")
        self.assertEqual(set(listed), claude_bridge.ALLOWED_BUILTINS)
        self.assertEqual(len(listed), len(set(listed)))
        self.assertTrue(all(listed))  # never empty: see NO_TOOLS_NOTE
        self.assertFalse(set(listed) & set(
            claude_bridge.DEFAULT_DISALLOWED_TOOLS.split(",")))


class UsageConditionsTest(BridgeBase):
    """The usage log says how the CLI was started (`cli`, `mcp`) and whether
    its init event showed only reviewed built-ins (`init`), whatever the
    run's outcome: alerts.builtin_conditions decides on them (issue 216)."""

    def call(self, **kw):
        kw.setdefault("base_dir", self.base)
        kw.setdefault("connect_delay", 0)
        kw.setdefault("attempts", 1)
        return claude_bridge.call_tools(SECRET_PROMPT, {TOOL_A: {}}, **kw)

    def last(self):
        return self.usage_lines()[-1]

    def test_a_successful_run_names_its_cli_its_servers_and_the_check(self):
        self.stream(good_stream())
        self.call()
        entry = self.last()
        self.assertEqual(entry["outcome"], "ok")
        self.assertEqual(entry["init"], "ok")
        self.assertEqual(entry["mcp"], "default")
        self.assertEqual(entry["cli"], claude_bridge.cli_id(self.stub))
        self.assertRegex(entry["cli"], r"^[0-9a-f]{8}$")
        self.assertNotIn(str(self.root), json.dumps(entry))  # no path

    def test_a_failure_that_got_past_the_check_still_says_so(self):
        cases = {
            "missing_results": init() + result(),
            "error: tool returned an error: " + TOOL_A: (
                init() + tool_use("t1", TOOL_A)
                + tool_result("t1", "boom", is_error=True) + result()),
            "error: claude run failed: result subtype error_max_turns": (
                init() + result(subtype="error_max_turns", is_error=True)),
            "error: claude stream had no final result event": init(),
        }
        for outcome, stream in cases.items():
            with self.subTest(outcome=outcome):
                self.stream(stream)
                with contextlib.suppress(claude_bridge.BridgeError):
                    self.call()
                self.assertEqual(self.last()["outcome"], outcome)
                self.assertEqual(self.last()["init"], "ok")

    def test_a_cli_that_exits_non_zero_after_a_clean_init_says_so(self):
        self.stream(good_stream())
        (self.stub_dir / "exit").write_text("3")
        with self.assertRaises(claude_bridge.BridgeError):
            self.call()
        self.assertEqual(self.last()["outcome"],
                         "error: claude exited with code 3")
        self.assertEqual(self.last()["init"], "ok")

    def test_a_refused_run_carries_no_proof(self):
        self.stream(good_stream().replace('"Grep"]', '"Grep", "NewTool"]', 1))
        with self.assertRaises(claude_bridge.BridgeError):
            self.call()
        entry = self.last()
        self.assertIn(claude_bridge.UNEXPECTED_BUILTIN_ERROR, entry["outcome"])
        self.assertNotIn("init", entry)
        self.assertEqual((entry["mcp"], entry["cli"]),
                         ("default", claude_bridge.cli_id(self.stub)))

    def test_an_unreviewed_builtin_behind_another_failure_is_no_proof(self):
        # the run fails before the init check is reached
        self.stream(good_stream().replace('"Grep"]', '"Grep", "NewTool"]', 1))
        (self.stub_dir / "exit").write_text("3")
        with self.assertRaises(claude_bridge.BridgeError):
            self.call()
        self.assertEqual(self.last()["outcome"],
                         "error: claude exited with code 3")
        self.assertNotIn("init", self.last())

    def test_an_init_event_that_does_not_list_its_tools_is_no_proof(self):
        for tools in ("absent", None, {}, [1], ["Read", None]):
            with self.subTest(tools=tools):
                event = {"type": "system", "subtype": "init", "tools": tools}
                if tools == "absent":
                    del event["tools"]
                self.stream(good_stream().replace(init(), line(event), 1))
                self.call()  # the check itself still lets the run through
                self.assertEqual(self.last()["outcome"], "ok")
                self.assertNotIn("init", self.last())

    def test_no_init_event_a_bad_stream_and_a_timeout_are_no_proof(self):
        self.stream(good_stream().replace(init(), "", 1))
        with self.assertRaises(claude_bridge.BridgeError):
            self.call()
        self.assertNotIn("init", self.last())
        self.stream(init() + "not json\n" + result())
        with self.assertRaises(claude_bridge.BridgeError):
            self.call()
        self.assertNotIn("init", self.last())
        (self.stub_dir / "sleep").write_text("")
        self.stream(good_stream())
        with self.assertRaises(claude_bridge.BridgeError):
            self.call(timeout=1)
        self.assertNotIn("init", self.last())
        self.assertEqual(self.last()["cli"], claude_bridge.cli_id(self.stub))

    def test_every_init_event_of_the_stream_must_be_clean(self):
        dirty = line({"type": "system", "subtype": "init",
                      "tools": ["Read", "NewTool"]})
        self.assertTrue(claude_bridge._init_passed(
            [json.loads(init()), json.loads(init())]))
        self.assertFalse(claude_bridge._init_passed(
            [json.loads(init()), json.loads(dirty)]))
        self.assertFalse(claude_bridge._init_passed([]))
        self.assertTrue(claude_bridge._init_passed([json.loads(line(
            {"type": "system", "subtype": "init",
             "tools": ["Read", "mcp__srv_a__list"]}))]))

    def test_the_servers_a_run_loads_are_named(self):
        self.stream(init() + result(text="x"))
        claude_bridge.complete("p", model="sonnet", base_dir=self.base)
        self.assertEqual(self.last()["mcp"], "default")
        claude_bridge.complete("p", model="sonnet", base_dir=self.base,
                               strict_mcp=True)
        self.assertEqual(self.last()["mcp"], "none")
        self.stream(good_stream())
        path = self.root / "mcp.json"
        path.write_text('{"mcpServers": {}}')
        os.chmod(path, 0o600)
        self.call(mcp_config=str(path))
        named = self.last()["mcp"]
        self.assertRegex(named, r"^config:[0-9a-f]{8}$")
        self.call(mcp_config_bytes=b'{"mcpServers": {}}')
        self.assertEqual(self.last()["mcp"], named)

    def config_run(self, servers, stream=None):
        self.stream(good_stream() if stream is None else stream)
        self.call(mcp_config_bytes=json.dumps(
            {"mcpServers": servers}).encode("utf-8"))
        return self.last()

    def test_a_config_is_named_by_the_servers_it_loads(self):
        # two routines with different servers are not the same kind of run
        first = {"command": "/opt/tools/first-server", "args": ["--port=4111"],
                 "env": {"TOKEN_VALUE": "env-mark-value-0003"}}
        second = {"type": "http", "url": "https://mcp.example.invalid/second",
                  "headers": {"X-Mark": "header-mark-value-0004"}}
        one = self.config_run({"srv_a": first})["mcp"]
        other = self.config_run({"srv_b": second})["mcp"]
        both = self.config_run({"srv_a": first, "srv_b": second})["mcp"]
        for value in (one, other, both):
            self.assertRegex(value, r"^config:[0-9a-f]{8}$")
        self.assertEqual(len({one, other, both}), 3)
        # the names only: another definition, another order, the same kind
        self.assertEqual(self.config_run({"srv_a": second})["mcp"], one)
        self.assertEqual(
            self.config_run({"srv_b": first, "srv_a": second})["mcp"], both)
        logged = (self.base / "state" / "claude-usage.jsonl").read_text()
        for private in ("first-server", "4111", "TOKEN_VALUE",
                        "env-mark-value-0003", "example.invalid",
                        "header-mark-value-0004", "srv_a", "srv_b"):
            self.assertNotIn(private, logged)

    def test_one_server_of_a_config_is_that_servers_name(self):
        path = self.root / "mcp.json"
        path.write_text(json.dumps({"mcpServers": {
            "srv_a": {"command": "a"}, "srv_b": {"command": "b"}}}))
        os.chmod(path, 0o600)
        self.stream(good_stream())
        self.call(mcp_config_bytes=claude_bridge.read_mcp_server(
            str(path), "srv_a"))
        self.assertEqual(self.last()["mcp"],
                         self.config_run({"srv_a": {}})["mcp"])

    def test_a_config_whose_names_cannot_be_read_names_none(self):
        for unreadable in (b"not json", b"[]", b'"text"', b"7", b"\xff",
                           b'{"servers": {}}', b'{"mcpServers": ["srv_a"]}',
                           b"[" * 100000, None):
            with self.subTest(config=(unreadable or b"")[:20]):
                self.assertEqual(
                    claude_bridge.mcp_config_id(unreadable), "config")

    def servers_stream(self, *listed, tools=("ToolSearch", "Read")):
        event = {"type": "system", "subtype": "init", "tools": list(tools),
                 "mcp_servers": list(listed)}
        return good_stream().replace(init(), line(event), 1)

    def test_a_config_run_says_which_of_its_servers_connected(self):
        """A server that is configured and fails to connect attaches none of
        its tools: the run shows less than the one alerts compares it to."""
        up = lambda name: {"name": name, "status": "connected"}  # noqa: E731
        entry = self.config_run({"srv_a": {}, "srv_b": {}}, self.servers_stream(
            up("srv_a"), {"name": "srv_b", "status": "failed"}))
        self.assertEqual(entry["init"], "ok")
        self.assertEqual(len(entry["attached"]), 1)
        self.assertRegex(entry["attached"][0], r"^[0-9a-f]{8}$")
        both = self.config_run({"srv_a": {}, "srv_b": {}}, self.servers_stream(
            up("srv_b"), up("srv_a")))["attached"]
        self.assertEqual(len(both), 2)
        self.assertEqual(both, sorted(both))
        self.assertIn(entry["attached"][0], both)
        # any status but `connected` is a server that is not proven attached
        for status in ("pending", "needs-auth", "disabled", "Connected", ""):
            with self.subTest(status=status):
                self.assertNotIn("attached", self.config_run(
                    {"srv_a": {}}, self.servers_stream(
                        {"name": "srv_a", "status": status})))

    def test_a_refused_run_says_which_servers_connected(self):
        self.stream(self.servers_stream(
            {"name": "srv_a", "status": "connected"},
            tools=("Read", "NewTool")))
        with self.assertRaises(claude_bridge.BridgeError):
            self.call(mcp_config_bytes=b'{"mcpServers": {"srv_a": {}}}')
        entry = self.last()
        self.assertIn(claude_bridge.UNEXPECTED_BUILTIN_ERROR, entry["outcome"])
        self.assertEqual(len(entry["attached"]), 1)

    def test_an_init_event_that_does_not_list_its_servers_says_nothing(self):
        self.assertNotIn("attached", self.config_run({"srv_a": {}}))
        for listed in ("srv_a", {"srv_a": "connected"}, None, 7):
            with self.subTest(listed=listed):
                event = {"type": "system", "subtype": "init",
                         "tools": ["Read"], "mcp_servers": listed}
                self.assertNotIn("attached", self.config_run(
                    {"srv_a": {}},
                    good_stream().replace(init(), line(event), 1)))
        for row in ("srv_a", {"name": "srv_a"}, {"status": "connected"},
                    {"name": 7, "status": "connected"},
                    {"name": "srv_a", "status": True}):
            with self.subTest(row=row):
                self.assertNotIn("attached", self.config_run(
                    {"srv_a": {}}, self.servers_stream(
                        {"name": "srv_b", "status": "connected"}, row)))
        # a server must be connected in every init event of the stream
        up = {"name": "srv_a", "status": "connected"}
        events = [json.loads(self.servers_stream(up).splitlines()[0])] * 2
        self.assertEqual(len(claude_bridge._attached_servers(events)), 1)
        events[1] = {"type": "system", "subtype": "init", "tools": []}
        self.assertIsNone(claude_bridge._attached_servers(events))
        self.assertIsNone(claude_bridge._attached_servers([]))

    def test_the_users_own_connectors_are_not_listed(self):
        # without a config the servers are the user's, signed in or not for
        # reasons of their own: the row says `default` and nothing more
        self.stream(self.servers_stream(
            {"name": "srv_a", "status": "connected"}))
        self.call()
        self.assertEqual(self.last()["mcp"], "default")
        self.assertNotIn("attached", self.last())

    def test_the_cli_is_the_path_not_what_it_points_at(self):
        # an update behind the same path is the same CLI; another path is not
        link = self.root / "link"
        link.symlink_to(self.stub)
        self.assertNotEqual(claude_bridge.cli_id(link),
                            claude_bridge.cli_id(self.stub))
        self.assertEqual(claude_bridge.cli_id(str(self.stub)),
                         claude_bridge.cli_id(self.stub))
        self.stream(good_stream())
        with mock.patch.dict(os.environ,
                             {"WORKSPACE_DAEMON_CLAUDE_BIN": str(link)}):
            self.call()
        self.assertEqual(self.last()["cli"], claude_bridge.cli_id(link))

    def test_a_call_refused_before_it_starts_logs_nothing(self):
        (self.base / "state").mkdir()
        (self.base / "state" / "PAUSED").write_text("x\n")
        with self.assertRaises(claude_bridge.PausedError):
            self.call()
        self.assertFalse((self.base / "state" / "claude-usage.jsonl").exists())

    def test_the_log_and_the_alert_agree(self):
        """Rows the bridge writes, read back by the alert: refused, then a
        run that fails after the check."""
        from workspace_daemon import alerts
        self.stream(good_stream().replace('"Grep"]', '"Grep", "NewTool"]', 1))
        with self.assertRaises(claude_bridge.BridgeError):
            self.call()
        usage = lambda: claude_bridge.recent_usage(self.base)  # noqa: E731
        self.assertEqual(list(alerts.builtin_conditions(usage())),
                         [alerts.BUILTIN_ALERT])
        self.stream(init() + result())
        with self.assertRaises(claude_bridge.BridgeError):
            self.call()
        self.assertEqual(self.last()["outcome"], "missing_results")
        self.assertEqual(alerts.builtin_conditions(usage()), {})


if __name__ == "__main__":
    unittest.main()
