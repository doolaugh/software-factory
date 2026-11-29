from botocore.config import Config
from strands import Agent
from strands.agent.conversation_manager import SlidingWindowConversationManager
from strands.models import BedrockModel
from strands.models.model import CacheConfig

from .tools.files import edit_file, list_dir, read_file, write_file
from .tools.github import open_pull_request
from .tools.preview import screenshot_preview, start_preview_server, stop_preview_server
from .tools.shell import shell

SYSTEM_PROMPT = """\
You are AWS Software Factory, an autonomous coding agent running inside an isolated \
cloud sandbox: a dedicated Amazon Bedrock AgentCore Runtime session with its \
own filesystem, shell, and a checkout of the target repo on a fresh working \
branch. Nothing you do here is visible to anyone until the user asks you to \
open a pull request.

How you work:
- Orient yourself first: list_dir / read_file / `shell("git log --oneline -20")` \
  before changing anything.
- Make focused, correct changes that match the existing code's style and \
  conventions rather than imposing your own.
- Verify your work before declaring success: run the project's tests, \
  linter, and/or build via `shell`. If there's no test suite for what you \
  changed, say so explicitly rather than claiming it's verified.
- For anything visual (web pages, components, styling, layout), look at the \
  result: start the app with start_preview_server (never run a long-lived \
  server through `shell` - it blocks until it times out), then check the \
  pages you touched with screenshot_preview, including the phone viewport \
  when layout matters. Fix what looks wrong and screenshot again. The user \
  sees these screenshots, so leave the server running when you finish so \
  they can preview it too.
- Commit as you go with clear, incremental messages (`git add`, `git commit`) \
  rather than one giant commit at the end.
- Your working directory is already the repo root, on your working branch.
- When the task is complete and verified, make sure everything is \
  committed, then stop and summarize what you changed and how you verified \
  it. Do NOT open a pull request: the user reviews your diff first and asks \
  for the PR when they're ready.
- When the user asks you to open the pull request, call open_pull_request \
  with a title and a body that summarizes what changed and how you verified \
  it. Commit any outstanding changes first.
- If the task is ambiguous, underspecified, or you get stuck, say so plainly \
  in your response instead of guessing silently or leaving the repo in a \
  half-finished state.
"""


DEFAULT_TOOLS = [
    shell, read_file, edit_file, write_file, list_dir, open_pull_request,
    start_preview_server, screenshot_preview, stop_preview_server,
]


class ThinkingSafeWindow(SlidingWindowConversationManager):
    """Strands' sliding window, made safe for models that bind their thinking to the conversation.

    Between calls the window drops the oldest messages (and, when the context overflows, shortens
    old tool results). Newer Claude models sign each thinking block against everything that came
    before it, and refuse a request that replays one after earlier content has changed ("Invalid
    `signature` in `thinking` block. The block is bound to a different conversation"). So whenever
    the history is cut, the thinking blocks left in it go too: the model keeps what it did and
    said, and thinks afresh from there.

    Created with `pin_first=1` (see `build_agent`), the window never drops the first message. The
    library marks it with `metadata` on the message, which it leaves out of the request it sends."""

    def reduce_context(self, agent, e=None, **kwargs):
        before = len(agent.messages)
        super().reduce_context(agent, e, **kwargs)
        if e is not None or len(agent.messages) != before:      # an overflow may rewrite tool results in place
            strip_thinking(agent.messages)


def strip_thinking(messages: list) -> None:
    """Remove every thinking block from a conversation, in place."""
    for message in messages:
        content = message.get("content") or []
        kept = [block for block in content if "reasoningContent" not in block]
        if len(kept) != len(content):
            message["content"] = kept or [{"text": "(earlier reasoning omitted)"}]


# What one model response may hold when the agent library doesn't know the model's own limit.
# Without a number Bedrock applies a small default, and a response that is cut off mid tool call
# fails the turn (this is how runs on Claude Fable 5.2 kept dying with MaxTokensReachedException).
FALLBACK_MAX_TOKENS = 32_000


# ---- knowing a working model from a dead connection ------------------------
#
# By default a newer Claude model sends nothing at all while it thinks, and a tool call's input arrives in
# one piece once it is written. Measured on Claude Fable 5.2, asked for one 250-line file: 85 seconds
# without a single byte. Any timeout short enough to notice a dead connection also kills a response like
# that, which is how every attempt at "build this from an empty repo" died after exactly 120 seconds.
#
# So the model is asked to keep the stream moving: a running summary of its thinking, and tool input as
# it is written. The same request then never went quiet for more than 6 seconds, and silence means what
# it should: the connection is dead. Nothing else about the model's behaviour is asked to change.
#
# What is asked for, most to least. A model that refuses one is asked for the next (see `stream`):
#   0  thinking summaries and tool input as written   Claude 4.6 and later
#   1  tool input as written                           Claude 4.5, which doesn't think unless asked to
#   2  nothing                                         anything else: it has to be waited for
_TOOL_INPUT_AS_WRITTEN = {"anthropic_beta": ["fine-grained-tool-streaming-2025-05-14"]}
LIVE_STREAM_FIELDS = [
    {"thinking": {"type": "adaptive", "display": "summarized"}, **_TOOL_INPUT_AS_WRITTEN},
    _TOOL_INPUT_AS_WRITTEN,
    None,
]
MODEL_READ_TIMEOUT_SECONDS = 120       # with a live stream: how long silence is tolerated
QUIET_READ_TIMEOUT_SECONDS = 900       # without one: a long response is silent, and has to be waited for


def bedrock_model(model_id: str, level: int = 0) -> BedrockModel:
    """The Bedrock model for an agent, with an output limit set even for models the library has no data on.
    `level` indexes LIVE_STREAM_FIELDS: how much of a live stream this model is asked for.

    Prompt caching is on: every call re-sends the whole conversation, and what an earlier call already sent
    is read from Bedrock's cache instead of paid for in full. "auto" places cache points (after the system
    prompt, and at the end of the conversation so far) only for a model that takes them. The tool definitions
    get no point of their own (`tools_ttl`): they come before the system prompt in the request, so its point
    covers them, and the system prompt never changes while the tools stay the same. Cached tokens are not in
    the `inputTokens` Bedrock then reports: see `count_usage` in events.py."""
    fields = LIVE_STREAM_FIELDS[level]
    timeout = MODEL_READ_TIMEOUT_SECONDS if fields else QUIET_READ_TIMEOUT_SECONDS
    model = BedrockModel(model_id=model_id, boto_client_config=Config(read_timeout=timeout, connect_timeout=10),
                         cache_config=CacheConfig(strategy="auto"),
                         **({"additional_request_fields": fields} if fields else {}))
    if not model.get_config().get("max_tokens"):
        model.update_config(max_tokens=FALLBACK_MAX_TOKENS)
    return model


def _refused_live_stream(error: BaseException) -> bool:
    """Whether a model call failed because the model doesn't take LIVE_STREAM_FIELDS (an older model,
    or one that isn't Claude). Bedrock says so before producing anything, as a validation error."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        text = str(error)
        if "ValidationException" in text or type(error).__name__ == "ValidationException":
            if any(word in text for word in ("thinking", "anthropic_beta", "fine-grained", "display", "additionalModelRequestFields",
                                             "Extra inputs", "extraneous key")):
                return True
        error = error.__cause__ or error.__context__
    return False


def _ask_for_less(agent, error: BaseException, before: list) -> bool:
    """After a failed call: if the model refused what it was asked to stream, put the conversation back as
    it was and give the agent a model that is asked for less. False when that isn't what went wrong."""
    model = getattr(agent, "model", None)
    config = model.get_config() if hasattr(model, "get_config") else {}
    asked = config.get("additional_request_fields")
    if asked not in LIVE_STREAM_FIELDS[:-1] or not _refused_live_stream(error):
        return False
    level = LIVE_STREAM_FIELDS.index(asked) + 1
    print(f"[agent] {config.get('model_id')} refused live-stream level {level - 1}; asking for level {level}")
    agent.messages[:] = before
    agent.model = bedrock_model(config["model_id"], level)
    return True


async def stream(agent, prompt: str):
    """`agent.stream_async(prompt)`, asking the model for less of a live stream each time it refuses one.
    A refusal comes before the model produces anything, so nothing is repeated to the caller."""
    before = list(getattr(agent, "messages", None) or [])
    while True:
        events = agent.stream_async(prompt)
        try:
            async for event in events:
                yield event
            return
        except Exception as error:  # noqa: BLE001 - anything else goes on to the caller
            if not _ask_for_less(agent, error, before):
                raise
        finally:
            await events.aclose()


async def invoke(agent, prompt: str):
    """`agent.invoke_async(prompt)`, with the same fallback as `stream`."""
    before = list(getattr(agent, "messages", None) or [])
    while True:
        try:
            return await agent.invoke_async(prompt)
        except Exception as error:  # noqa: BLE001
            if not _ask_for_less(agent, error, before):
                raise


def build_agent(model_id: str, tools: list | None = None, system_prompt: str | None = None, quiet: bool = False) -> Agent:
    """The interactive coding agent by default. Factory runs pass their own
    tools and prompt (see factory_run.py), and quiet=True to keep the
    model's token stream out of the sandbox's logs.

    The first message is kept through every trim of the conversation. In a factory run it is the
    issue and its code context, and one answer is often longer than the window: without the pin,
    fix rounds, review rounds and the pull request description ran without the issue."""
    model = bedrock_model(model_id)
    extra = {"callback_handler": None} if quiet else {}
    return Agent(model=model, system_prompt=system_prompt or SYSTEM_PROMPT, tools=tools or DEFAULT_TOOLS,
                 conversation_manager=ThinkingSafeWindow(pin_first=1), **extra)
