"""Read prompts of the hosted-connector routines give the model a fixed
`intent` text, so it does not invent one (the gateway may require the
argument, and the bridge ignores it only as a short string)."""
import datetime
import unittest

from workspace_daemon import calendar_cache, claude_bridge, gmail_mcp
from workspace_daemon import mila_source, slack_mcp

NOW = datetime.datetime(2026, 10, 22, 8, 30, tzinfo=datetime.timezone.utc)
ARGS = {"calendar_id": "primary", "time_min": "2026-10-20T08:30:00Z",
        "time_max": "2026-10-22T08:30:00Z", "max_results": 7}
CFG = {"list_tool": "mcp__claude_ai_Example__list_events",
       "get_tool": "mcp__claude_ai_Example__get_event"}
TOOL = "mcp__claude_ai_Example__read"


class PromptIntentTest(unittest.TestCase):
    def check(self, prompt):
        self.assertIn('If a tool has an `intent` argument, pass "Scheduled '
                      'sync: ', prompt)
        start = prompt.index('pass "') + len('pass "')
        text = prompt[start:prompt.index('"', start)]
        self.assertLessEqual(len(text), 100)

    def test_the_helper_sentence(self):
        sentence = claude_bridge.intent_sentence("Scheduled sync: x")
        self.assertIn('"Scheduled sync: x"', sentence)

    def test_slack_and_gmail_reads(self):
        calls = [{"query": "a"}]
        self.check(slack_mcp._call_prompt(TOOL, calls, "search"))
        self.check(gmail_mcp._call_prompt(TOOL, calls, "search"))

    def test_gmail_write(self):
        prompt = gmail_mcp.write_prompt(
            [("archive", TOOL, {"message_ids": ["0123456789abcdef"]})])
        self.check(prompt)

    def test_calendar_reads(self):
        self.check(calendar_cache._fetch_prompt(
            dict(CFG, calendar_id="primary"), NOW))
        self.check(calendar_cache._invite_prompt(CFG, ARGS))

    def test_mila_read(self):
        self.check(mila_source._fetch_prompt(CFG["list_tool"], ARGS))


if __name__ == "__main__":
    unittest.main()
