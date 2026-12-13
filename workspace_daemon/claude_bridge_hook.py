"""PreToolUse hook enforcing the headless Claude bridge allowlist.

Runs as a standalone script (`python -I claude_bridge_hook.py <allowlist.json>`)
so it must stay stdlib-only with no package imports. Claude Code pipes the tool
call as JSON on stdin; this prints a PreToolUse permission decision. Anything
unexpected denies: a hook that errors open would defeat the allowlist.
"""
import hashlib
import json
import os
import re
import sys

SELECT_PREFIX = "select:"

# Meta arguments a connector gateway adds to (some) MCP tools, e.g. a required
# "intent" ("why are you calling this tool"). They carry no payload, so a call
# is compared to its pins ignoring them, but only as short strings: anything
# else in those slots is an ordinary unexpected argument.
GATEWAY_META_KEYS = ("intent", "llm_model", "conversation_id")
GATEWAY_META_MAX_CHARS = 300
# Only hosted connector tools get the exemption: a local tool may take one of
# these names as a real argument, which then stays pinned or denied.
HOSTED_TOOL = re.compile(r"^mcp__claude_ai_[A-Za-z0-9_-]+__")


def _same(left, right):
    """Exact JSON equality: True != 1 and 1 != 1.0 (Python == would pass both)."""
    try:
        return (json.dumps(left, sort_keys=True)
                == json.dumps(right, sort_keys=True))
    except (TypeError, ValueError):
        return False


def without_meta(tool_input, keep=(), tool=None):
    """`tool_input` minus gateway meta keys holding a bounded string.

    Only for a hosted connector tool (`tool` names one); any other tool, or no
    tool name, drops nothing. A key in `keep` (a pinned key) is never dropped;
    a meta key with any other kind of value (non-string, too long) stays and
    so counts as extra.
    """
    if not isinstance(tool, str) or not HOSTED_TOOL.match(tool):
        return dict(tool_input)
    return {
        key: value for key, value in tool_input.items()
        if key in keep or not (
            key in GATEWAY_META_KEYS and isinstance(value, str)
            and len(value) <= GATEWAY_META_MAX_CHARS)
    }


def matches_pins(tool_input, pinned, allow_extra=False, tool=None):
    """True when every pinned key is present with its exact value and, unless
    `allow_extra`, nothing else is, gateway meta keys of a hosted tool `tool`
    aside. The one place this comparison lives: the hook, the stream re-check
    and the routines' result checks all use it (they pass the tool name)."""
    return mismatch(tool_input, pinned, allow_extra, tool) is None


def mismatch(tool_input, pinned, allow_extra=False, tool=None):
    """None when the input matches its pins, else a short reason naming the
    offending key (`matches_pins` is this, as a bool)."""
    if not isinstance(tool_input, dict) or not isinstance(pinned, dict):
        return "has malformed arguments"
    for key, value in pinned.items():
        if key not in tool_input or not _same(tool_input[key], value):
            return f"argument {key} does not match its pin"
    if allow_extra:
        return None
    if set(without_meta(tool_input, keep=pinned, tool=tool)) != set(pinned):
        return "has arguments outside its pins"
    return None


def decide(payload, tools, exact_args=False):
    """Return (allowed, reason) for one tool call against {name: pins}.

    By default a call must carry every pinned argument with its exact value;
    extra arguments are allowed. With `exact_args` the call must carry exactly
    the pinned arguments and nothing else (for writes, where an extra argument
    such as a notification flag would change what the call does), except the
    gateway meta keys (see GATEWAY_META_KEYS) as short strings.

    Raises ValueError on malformed input; main() turns that into a deny.
    """
    if not isinstance(payload, dict) or not isinstance(tools, dict):
        raise ValueError("malformed hook input")
    name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if not isinstance(name, str) or not isinstance(tool_input, dict):
        raise ValueError("malformed hook input")

    if name == "ToolSearch":
        query = tool_input.get("query")
        if not isinstance(query, str) or not query.startswith(SELECT_PREFIX):
            return False, "ToolSearch is limited to select: queries"
        wanted = [part.strip() for part in query[len(SELECT_PREFIX):].split(",")]
        if not wanted or any(not part or part not in tools for part in wanted):
            return False, "ToolSearch selected a tool outside the allowlist"
        return True, "allowlisted tool search"

    pins = tools.get(name)
    if pins is None:
        return False, f"tool {name} is not allowlisted"
    if not isinstance(pins, dict):
        raise ValueError("malformed allowlist")
    reason = mismatch(tool_input, pins, allow_extra=not exact_args, tool=name)
    if reason is not None:
        return False, f"tool {name} {reason}"
    return True, "allowlisted tool call"


def _claim_call(run_dir, name, limit):
    """True when this call of `name` is within `limit` allowed calls in this
    run. Each allowed call claims one marker file with O_EXCL in the 0700 run
    directory, so separate hook processes (parallel tool calls) cannot both
    take the last slot. Raises OSError on anything unexpected (the caller
    denies)."""
    claims = os.path.join(run_dir, "calls")
    os.makedirs(claims, mode=0o700, exist_ok=True)
    tag = hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]
    for slot in range(limit):
        try:
            fd = os.open(os.path.join(claims, f"{tag}-{slot}"),
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        os.close(fd)
        return True
    return False


def _emit(allowed, reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "allow" if allowed else "deny",
        "permissionDecisionReason": reason,
    }}))


def main(argv, stdin):
    try:
        with open(argv[1], encoding="utf-8") as handle:
            doc = json.load(handle)
        tools = doc["tools"]
        exact_args = doc.get("exact_args", False) is True
        max_calls = doc.get("max_calls")
        if max_calls is not None and (not isinstance(max_calls, int)
                                      or isinstance(max_calls, bool)
                                      or max_calls < 1):
            raise ValueError("malformed allowlist")
        payload = json.load(stdin)
        allowed, reason = decide(payload, tools, exact_args)
        if (allowed and max_calls is not None
                and payload["tool_name"] in tools
                and not _claim_call(os.path.dirname(os.path.abspath(argv[1])),
                                    payload["tool_name"], max_calls)):
            allowed, reason = False, (
                f"tool {payload['tool_name']} may be called at most "
                f"{max_calls} time(s) in this run")
        _emit(allowed, reason)
        return 0
    except Exception:  # fail closed on anything, including a bad allowlist
        try:
            _emit(False, "bridge hook error")
        except Exception:
            pass  # exit 2 still blocks the call
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv, sys.stdin))
