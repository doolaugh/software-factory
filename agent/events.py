"""Translate Strands' stream events into the client event schema documented
in agent/main.py. Shared by interactive sessions (main.py) and unattended
factory runs (factory_run.py)."""

import base64

from . import preview

# Tool inputs/outputs can be whole files or long command output; cap what goes
# over the wire. The full content stays in the agent's context and in logs.
_MAX_FIELD_CHARS = 2000


def cap(value):
    if isinstance(value, str) and len(value) > _MAX_FIELD_CHARS:
        return value[:_MAX_FIELD_CHARS] + f"... [{len(value) - _MAX_FIELD_CHARS} more chars]"
    if isinstance(value, dict):
        return {k: cap(v) for k, v in value.items()}
    return value


def new_usage() -> dict:
    """An empty token count. `input_tokens` is all input, cached or not; the cache counts say how much
    of it was read from the prompt cache and how much was written to it."""
    return {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}


def total_tokens(usage: dict) -> int:
    """The tokens a count holds: what budgets and spend are measured in. The cache counts are part of
    `input_tokens` already, so summing every value would count cached tokens twice."""
    return usage.get("input_tokens", 0) + usage.get("output_tokens", 0)


def count_usage(usage: dict, reported: dict) -> None:
    """Add what the model reported (one call's usage, or a sum of calls) to a token count.

    With prompt caching on, Bedrock leaves cached tokens out of `inputTokens` and reports them in
    `cacheReadInputTokens` and `cacheWriteInputTokens`, both absent when caching is off. A provider
    that counts them inside `inputTokens` shows it by `totalTokens` being input plus output alone
    (the rule in the docstring of strands.types.event_loop.Usage); its input is taken as it is."""
    fresh, output = reported.get("inputTokens") or 0, reported.get("outputTokens") or 0
    read, write = reported.get("cacheReadInputTokens") or 0, reported.get("cacheWriteInputTokens") or 0
    included = reported.get("totalTokens") == fresh + output
    usage["input_tokens"] = usage.get("input_tokens", 0) + (fresh if included else fresh + read + write)
    usage["output_tokens"] = usage.get("output_tokens", 0) + output
    usage["cache_read_tokens"] = usage.get("cache_read_tokens", 0) + read
    usage["cache_write_tokens"] = usage.get("cache_write_tokens", 0) + write


def client_events(event: dict, usage: dict):
    """Translate one Strands stream event into zero or more client events."""
    model_event = event.get("event")
    if isinstance(model_event, dict):
        text = model_event.get("contentBlockDelta", {}).get("delta", {}).get("text")
        if text:
            yield {"type": "text", "text": text}
        tokens = model_event.get("metadata", {}).get("usage")
        if tokens:
            count_usage(usage, tokens)
        return

    message = event.get("message")
    if isinstance(message, dict):
        for block in message.get("content", []):
            if "toolUse" in block:
                tool = block["toolUse"]
                yield {"type": "tool_call", "name": tool.get("name"), "input": cap(tool.get("input", {}))}
            elif "toolResult" in block:
                result = block["toolResult"]
                content = [c for c in result.get("content", []) if isinstance(c, dict)]
                output = "\n".join(c["text"] for c in content if "text" in c)
                yield {"type": "tool_result", "status": result.get("status", "success"), "output": cap(output)}
                for c in content:
                    image = c.get("image", {}).get("source", {}).get("bytes")
                    if image:  # a screenshot the agent took: show it to the user too
                        yield preview_event(image, preview.last_shot or {}, "agent")


def preview_event(image: bytes, info: dict, source: str) -> dict:
    return {"type": "preview", "source": source, "format": "jpeg", **info, "image": base64.b64encode(image).decode()}
