"""The on-device Ollama client. The network is always faked."""
import http.client
import io
import json
import socket
import unittest
import urllib.error
from unittest import mock

from workspace_daemon import local_llm


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def reply(content):
    return FakeResponse(json.dumps({"message": {"content": content}}).encode())


class FakeOpener:
    """Stands in for the opener: answers in order, records each request."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def http_error(code):
    return urllib.error.HTTPError("http://localhost", code, "x", {}, None)


class ChatTextTest(unittest.TestCase):
    def call(self, opener, **kwargs):
        with mock.patch.object(local_llm, "_opener", return_value=opener):
            return local_llm.chat_text(
                "http://localhost:11434/", "m:1",
                [{"role": "user", "content": "hi", "images": ["QUJD"]}],
                **kwargs)

    def test_request_shape(self):
        opener = FakeOpener(reply("hello"))
        text = self.call(opener, timeout=7, options={"num_predict": 50},
                         keep_alive=600, think=False)
        self.assertEqual(text, "hello")
        ((request, timeout),) = opener.requests
        self.assertEqual(timeout, 7)
        self.assertEqual(request.full_url, "http://localhost:11434/api/chat")
        body = json.loads(request.data)
        self.assertEqual(body["model"], "m:1")
        self.assertIs(body["stream"], False)
        self.assertIs(body["think"], False)
        self.assertEqual(body["keep_alive"], 600)
        self.assertEqual(body["options"], {"num_predict": 50, "temperature": 0})
        self.assertEqual(body["messages"][0]["images"], ["QUJD"])
        self.assertNotIn("format", body)

    def test_think_is_left_out_unless_asked_for(self):
        opener = FakeOpener(reply("x"))
        self.call(opener)
        body = json.loads(opener.requests[0][0].data)
        self.assertNotIn("think", body)
        self.assertNotIn("keep_alive", body)

    def test_a_model_that_rejects_think_is_asked_again_without_it(self):
        opener = FakeOpener(http_error(400), reply("ok"))
        self.assertEqual(self.call(opener, think=False), "ok")
        first, second = (json.loads(r.data) for r, _t in opener.requests)
        self.assertIn("think", first)
        self.assertNotIn("think", second)

    def test_other_errors_are_not_retried(self):
        opener = FakeOpener(http_error(500))
        with self.assertRaises(local_llm.LocalLLMHTTPError) as ctx:
            self.call(opener, think=False)
        self.assertEqual(ctx.exception.status, 500)
        self.assertEqual(len(opener.requests), 1)

    def test_missing_model_is_its_own_error(self):
        with self.assertRaises(local_llm.LocalLLMModelMissing):
            self.call(FakeOpener(http_error(404)))

    def test_down_and_slow_servers_are_told_apart(self):
        down = urllib.error.URLError(ConnectionRefusedError(61, "refused"))
        with self.assertRaises(local_llm.LocalLLMUnavailable) as ctx:
            self.call(FakeOpener(down))
        self.assertNotIsInstance(ctx.exception, local_llm.LocalLLMTimeout)
        for slow in (socket.timeout("t"), TimeoutError("t"),
                     urllib.error.URLError(socket.timeout("t"))):
            with self.assertRaises(local_llm.LocalLLMTimeout):
                self.call(FakeOpener(slow))

    def test_bad_replies_never_echo_content(self):
        marker = "QUOKKA-ZEBRA-4417"
        for answer in (FakeResponse(b"not json " + marker.encode()),
                       FakeResponse(json.dumps({"x": marker}).encode()),
                       FakeResponse(json.dumps(
                           {"message": {"content": [marker]}}).encode())):
            with self.assertRaises(local_llm.LocalLLMError) as ctx:
                self.call(FakeOpener(answer))
            self.assertNotIn(marker, str(ctx.exception))


class HelpersTest(unittest.TestCase):
    def test_loopback_urls(self):
        for url in ("http://localhost:11434", "http://127.0.0.1:11434/",
                    "http://[::1]:11434", "https://localhost"):
            self.assertTrue(local_llm.is_loopback_url(url), url)
        for url in ("http://192.168.1.20:11434", "http://example.com",
                    "http://localhost.evil.example", "http://localhost@evil.example",
                    "ftp://localhost", "localhost:11434", "http://localhost:99999",
                    "http://evil.com@localhost:11434",
                    "http://user:pass@localhost:11434",
                    "http://localhost:11434@evil.example",
                    "http://localhost:11434?x=1", "http://localhost:11434/#f",
                    "http://localhost:11434/;p", "http://localhost:/x",
                    "http://localhost\\@evil.example", " http://localhost",
                    "http://localhost:11434 ", "", None, 5):
            self.assertFalse(local_llm.is_loopback_url(url), url)

    def test_redirects_are_not_followed(self):
        handler = local_llm._NoRedirect()
        self.assertIsNone(handler.redirect_request(
            mock.Mock(), mock.Mock(), 307, "x", {}, "http://evil.example"))

    def test_model_probe(self):
        listing = json.dumps({"models": [{"name": "m:1"}, {"name": "n:latest"}]})
        for model, expected in (("m:1", True), ("n", True), ("m:2", False),
                                ("o", False)):
            opener = FakeOpener(FakeResponse(listing.encode()))
            with mock.patch.object(local_llm, "_opener", return_value=opener):
                self.assertIs(
                    local_llm.model_available("http://localhost:11434", model),
                    expected, model)
        down = FakeOpener(urllib.error.URLError(ConnectionRefusedError()))
        with mock.patch.object(local_llm, "_opener", return_value=down):
            self.assertFalse(
                local_llm.model_available("http://localhost:11434", "m:1"))

    def test_model_probe_matches_the_name_or_the_model_field(self):
        listing = json.dumps({"models": [{"model": "only-model:2"},
                                         {"name": "only-name:3"}]})
        for model, expected in (("only-model:2", True), ("only-name:3", True),
                                ("other:1", False)):
            opener = FakeOpener(FakeResponse(listing.encode()))
            with mock.patch.object(local_llm, "_opener", return_value=opener):
                self.assertIs(
                    local_llm.model_available("http://localhost:11434", model),
                    expected, model)

    def test_a_malformed_reply_never_raises_out_of_the_probe_or_the_chat(self):
        for error in (http.client.BadStatusLine("x"),
                      http.client.IncompleteRead(b"ab", 5),
                      http.client.InvalidURL("x"),
                      http.client.RemoteDisconnected("x")):
            opener = FakeOpener(error)
            with mock.patch.object(local_llm, "_opener", return_value=opener):
                self.assertFalse(local_llm.model_available(
                    "http://localhost:11434", "m:1"), error)
            opener = FakeOpener(error)
            with mock.patch.object(local_llm, "_opener", return_value=opener):
                with self.assertRaises(local_llm.LocalLLMUnavailable):
                    local_llm.chat_text("http://localhost:11434", "m:1", [])
        # Also when the failure happens while the body is read.
        class Broken(FakeResponse):
            def read(self, *_args):
                raise http.client.IncompleteRead(b"ab", 5)

        with mock.patch.object(local_llm, "_opener",
                               return_value=FakeOpener(Broken(b""))):
            self.assertFalse(local_llm.model_available(
                "http://localhost:11434", "m:1"))
        with mock.patch.object(local_llm, "_opener",
                               return_value=FakeOpener(Broken(b""))):
            with self.assertRaises(local_llm.LocalLLMUnavailable):
                local_llm.chat_json("http://localhost:11434", "m:1", [], {})


if __name__ == "__main__":
    unittest.main()
