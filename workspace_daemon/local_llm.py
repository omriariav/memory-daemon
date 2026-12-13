"""Minimal on-device LLM client (Ollama HTTP API) for privacy-sensitive steps.

Transcript matching must not send raw text to a cloud model, so this module
only ever talks to a locally running Ollama server over plain HTTP using the
standard library.  It never logs prompts or model output.
"""
import http.client
import json
import re
import socket
import urllib.error
import urllib.request
from urllib.parse import urlparse

DEFAULT_BASE_URL = "http://localhost:11434"
DEFAULT_TIMEOUT = 120.0
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


class LocalLLMError(RuntimeError):
    """The local model answered, but not with usable structured JSON."""


class LocalLLMUnavailable(LocalLLMError):
    """The local model server could not be reached or timed out."""


class LocalLLMTimeout(LocalLLMUnavailable):
    """The local model server was reached but did not answer in time."""


class LocalLLMHTTPError(LocalLLMError):
    """The server answered with an HTTP error status (``status``)."""

    def __init__(self, status):
        super().__init__(f"local model returned HTTP {status}")
        self.status = status


class LocalLLMModelMissing(LocalLLMHTTPError):
    """The server does not have the model (Ollama answers HTTP 404)."""


_LOOPBACK_NETLOC_RE = re.compile(
    r"^(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?$", re.IGNORECASE)


def is_loopback_url(base_url):
    """True for an http(s) URL whose host is this machine (never a LAN or
    remote host, never a name that only starts with ``localhost``). The
    authority must be exactly ``host[:port]``: no user or password, no
    query, no fragment, no parameters."""
    if not isinstance(base_url, str):
        return False
    try:
        parsed = urlparse(base_url)
        parsed.port  # a bad port raises ValueError
    except ValueError:
        return False
    return (
        parsed.scheme in ("http", "https")
        and parsed.hostname in LOOPBACK_HOSTS
        and bool(_LOOPBACK_NETLOC_RE.match(parsed.netloc))
        and not (parsed.query or parsed.fragment or parsed.params)
        and "?" not in base_url and "#" not in base_url
        and not any(ch.isspace() or ch == "\\" for ch in base_url)
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None  # a local server must not send the request elsewhere


def _opener():
    # Never route a loopback call through an HTTP(S)_PROXY from the environment.
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect())


def _post(base_url, path, body, timeout):
    """POST ``body`` as JSON; the decoded JSON reply. Error text never
    includes the request or the reply."""
    url = str(base_url or DEFAULT_BASE_URL).rstrip("/") + path
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=payload, method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with _opener().open(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise LocalLLMModelMissing(404) from None
        raise LocalLLMHTTPError(exc.code) from None
    except (socket.timeout, TimeoutError):
        raise LocalLLMTimeout("local model server timed out") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            raise LocalLLMTimeout("local model server timed out") from None
        raise LocalLLMUnavailable("local model server unavailable") from None
    except (ConnectionError, OSError, http.client.HTTPException):
        # A malformed reply (bad status line, short read) is not a usable
        # server: the same as one that is down.
        raise LocalLLMUnavailable("local model server unavailable") from None
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        raise LocalLLMError("local model returned invalid JSON") from None


def chat_json(base_url, model, messages, schema, timeout=DEFAULT_TIMEOUT,
              options=None, keep_alive=None):
    """Run one deterministic chat turn constrained to ``schema``; return a dict.

    ``schema`` is passed in Ollama's ``format`` field (structured outputs) and
    temperature is pinned to 0.  Raises ``LocalLLMUnavailable`` when the server
    is down or too slow (callers retry later) and ``LocalLLMError`` for any
    malformed reply.  Error text never includes message content.
    """
    body = {
        "model": model,
        "messages": messages,
        "stream": False,
        "format": schema,
        "options": {**(options or {}), "temperature": 0},
    }
    if keep_alive is not None:
        body["keep_alive"] = keep_alive
    reply = _post(base_url, "/api/chat", body, timeout)
    try:
        content = reply["message"]["content"]
        value = json.loads(content)
    except (ValueError, KeyError, TypeError):
        raise LocalLLMError("local model returned invalid JSON") from None
    if not isinstance(value, dict):
        raise LocalLLMError("local model must return one JSON object")
    return value


def chat_text(base_url, model, messages, timeout=DEFAULT_TIMEOUT,
              options=None, keep_alive=None, think=None):
    """Run one deterministic chat turn and return the reply as text.

    For messages that carry ``images`` (base64). Temperature is pinned to 0.
    ``think=False`` asks a thinking-capable model to answer without its
    reasoning pass; a server or model that rejects the field (HTTP 400) is
    asked again without it. Raises ``LocalLLMTimeout`` / ``LocalLLMUnavailable``
    (server slow or down), ``LocalLLMModelMissing`` (model not pulled),
    ``LocalLLMHTTPError`` and ``LocalLLMError``; never includes content.
    """
    body = {
        "model": model,
        "messages": messages,
        "stream": False,
        "options": {**(options or {}), "temperature": 0},
    }
    if keep_alive is not None:
        body["keep_alive"] = keep_alive
    if think is not None:
        body["think"] = bool(think)
    try:
        reply = _post(base_url, "/api/chat", body, timeout)
    except LocalLLMHTTPError as exc:
        if exc.status != 400 or think is None:
            raise
        body.pop("think")
        reply = _post(base_url, "/api/chat", body, timeout)
    try:
        content = reply["message"]["content"]
    except (KeyError, TypeError):
        raise LocalLLMError("local model returned no message") from None
    if not isinstance(content, str):
        raise LocalLLMError("local model returned no text")
    return content


def model_available(base_url, model, timeout=3.0):
    """True when the server answers and lists ``model`` (a cheap probe).

    Never raises: any failure, including a malformed reply, is False.
    """
    try:
        url = str(base_url or DEFAULT_BASE_URL).rstrip("/") + "/api/tags"
        with _opener().open(url, timeout=timeout) as response:
            listing = json.loads(response.read().decode("utf-8"))
        names = set()
        for item in listing.get("models") or []:
            if isinstance(item, dict):
                names.update(
                    str(item[key]) for key in ("name", "model")
                    if isinstance(item.get(key), str)
                )
        return model in names or (
            ":" not in model and f"{model}:latest" in names)
    except Exception:
        return False
