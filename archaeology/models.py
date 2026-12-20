"""Model access behind one neutral request shape.

This module holds every vendor-specific detail: the wire format, the headers and
the cache. The agent loop above it receives a plain function, which is what lets
the whole loop be tested with scripted replies and no network.

A request is a system prompt, a list of turns and a list of tool schemas; a reply
is text plus tool calls.

Neutral shapes
    turn    {"role": "user", "text": str}
            {"role": "assistant", "text": str, "tool_calls": [call]}
            {"role": "tool", "results": [{"id": str, "content": str}]}
    call    {"id": str, "name": str, "args": dict}
    tool    {"name": str, "description": str, "parameters": json-schema}
    reply   {"text": str, "tool_calls": [call]}
"""
import hashlib
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"


class ModelAPIError(RuntimeError):
    """The model API refused a request; the message is the API's own explanation."""


def _post(url, headers, payload, cache_dir, timeout=120):
    """POST once, or return the cached response for an identical request.

    Keyed by the exact request, so a rerun costs nothing and replays the same
    decisions. That is what makes a measured run reproducible.
    """
    body = json.dumps(payload, sort_keys=True, default=str)
    cache = Path(cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / f"{hashlib.sha256((url + body).encode()).hexdigest()}.json"
    if path.exists():
        return json.loads(path.read_text()), True
    request = urllib.request.Request(url, data=body.encode(), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            parsed = json.loads(response.read())
    except urllib.error.HTTPError as err:
        # The API explains itself in the body (credit, quota, bad request); keep that.
        try:
            detail = json.loads(err.read())["error"]["message"]
        except (ValueError, KeyError, TypeError):
            detail = err.reason
        raise ModelAPIError(f"HTTP {err.code}: {detail}") from err
    path.write_text(json.dumps(parsed))
    return parsed, False


def _require(name):
    key = os.environ.get(name)
    if not key:
        raise RuntimeError(f"Set {name} in your environment to run the agent")
    return key


def _anthropic_turns(messages):
    """Neutral turns to Anthropic content blocks.

    Tool results must arrive as one user turn carrying every result block for the
    preceding assistant turn, which is why results are grouped in the neutral form.
    """
    turns = []
    for turn in messages:
        if turn["role"] == "user":
            turns.append({"role": "user", "content": [{"type": "text", "text": turn["text"]}]})
        elif turn["role"] == "assistant":
            blocks = []
            if turn.get("text"):
                blocks.append({"type": "text", "text": turn["text"]})
            blocks += [{"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["args"]}
                       for c in turn.get("tool_calls", [])]
            turns.append({"role": "assistant", "content": blocks})
        else:
            turns.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": r["id"], "content": r["content"]}
                for r in turn["results"]]})
    return turns


def anthropic_caller(model, max_tokens=2048, cache_dir="cache/model"):
    """A caller for the Anthropic Messages API.

    No sampling parameters are sent: current models reject `temperature`,
    `top_p` and `top_k`. Reruns stay reproducible through the response cache.
    """
    key = _require("ANTHROPIC_API_KEY")
    headers = {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION,
               "content-type": "application/json"}

    def call(system, messages, tools):
        payload = {"model": model, "max_tokens": max_tokens,
                   "system": system, "messages": _anthropic_turns(messages),
                   "tools": [{"name": t["name"], "description": t["description"],
                              "input_schema": t["parameters"]} for t in tools]}
        body, cached = _post(ANTHROPIC_URL, headers, payload, cache_dir)
        text = "".join(b.get("text", "") for b in body["content"] if b["type"] == "text")
        calls = [{"id": b["id"], "name": b["name"], "args": b.get("input") or {}}
                 for b in body["content"] if b["type"] == "tool_use"]
        usage = body.get("usage") or {}
        spent = 0 if cached else usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
        return {"text": text, "tool_calls": calls}, spent

    return call
