"""An independent review of the agent's diff before it becomes a pull request.

The reviewer is a second agent with a fresh context: it hasn't seen the
coding agent's reasoning, only the issue and the resulting diff, which is
what makes it useful - it can't be talked into the same blind spots. It can
read files for surrounding context but can't change anything.

Blocking findings go back to the coding agent as its next message, the same
way failing checks do.
"""

import json

from strands import Agent

from .coding_agent import bedrock_model, invoke
from .events import count_usage, new_usage
from .tools.factory import get_code_context
from .tools.files import list_dir, read_file

MAX_DIFF_CHARS = 60_000

REVIEW_PROMPT = """\
You are a senior engineer reviewing a change before it is opened as a pull \
request. You are given the issue it is meant to resolve and the full diff. \
Use read_file / list_dir / get_code_context to look at surrounding code when \
the diff alone isn't enough to judge.

Report only problems that matter:
- the change doesn't do what the issue asks, or only part of it
- bugs: wrong logic, unhandled errors, edge cases that will happen in practice
- security problems (injection, secrets in code, missing auth checks)
- behavior changes with no test where the repo clearly tests such things
- unrelated edits, leftover debugging code, or files that shouldn't be committed

Do not report style preferences, naming, or anything a linter enforces. The \
compiler, linter and tests are run separately, usually while you read, and \
what they find is reported without you. If the change is acceptable, \
approve it; an empty findings list is a good review.

End your reply with a JSON object and nothing after it:
{"verdict": "approve" | "request_changes",
 "summary": "one or two sentences",
 "findings": [{"severity": "blocking" | "note", "file": "path", "line": 0, "comment": "what is wrong and why"}]}
Use "request_changes" only when at least one finding is "blocking".
"""


def _verdict(data) -> dict | None:
    """The verdict a parsed JSON value holds, or None when it isn't one."""
    if not isinstance(data, dict) or "verdict" not in data:
        return None
    findings = [f for f in data.get("findings") or [] if isinstance(f, dict) and f.get("comment")]
    blocking = [f for f in findings if f.get("severity") == "blocking"]
    verdict = "request_changes" if data.get("verdict") == "request_changes" and blocking else "approve"
    return {"verdict": verdict, "summary": str(data.get("summary") or ""), "findings": findings}


def parse_verdict(text: str) -> dict:
    """Pull the JSON verdict out of the reviewer's reply. A reply we can't
    parse counts as an approval with a note: a reviewer malfunction
    shouldn't block work that passed every check.

    The verdict is plain text the reviewer was asked to end with, so nothing
    here depends on the model's provider. It is found when it is the last
    thing in the reply, inside a ```json fence, or followed by a closing
    sentence."""
    end = text.rfind("}")
    start = text.rfind("{", 0, end)
    while start != -1 and end != -1:
        try:
            data = json.loads(text[start:end + 1])
        except ValueError:
            data = None
        if (verdict := _verdict(data)):
            return verdict
        start = text.rfind("{", 0, start)
    # Not the object that ends at the reply's last brace: the words after the verdict hold a brace of their own
    # ("... `{}` is still accepted."). Take the last object in the reply that is a verdict, whatever follows it.
    start = text.rfind("{")
    while start != -1:
        try:
            data, _end = json.JSONDecoder().raw_decode(text, start)
        except ValueError:
            data = None
        if (verdict := _verdict(data)):
            return verdict
        start = text.rfind("{", 0, start)
    return {"verdict": "approve", "summary": "The reviewer's reply could not be parsed; treated as no findings.", "findings": []}


def findings_report(verdict: dict, blocking_only: bool = True) -> str:
    lines = []
    for f in verdict["findings"]:
        if blocking_only and f.get("severity") != "blocking":
            continue
        where = f"{f.get('file')}:{f.get('line')}" if f.get("file") and f.get("line") else (f.get("file") or "general")
        lines.append(f"- [{f.get('severity', 'note')}] {where}: {f['comment']}")
    return "\n".join(lines)


async def review(model_id: str, title: str, body: str, diff: str) -> tuple[dict, dict]:
    """Returns (verdict, token usage)."""
    reviewer = Agent(model=bedrock_model(model_id), system_prompt=REVIEW_PROMPT,
                     tools=[read_file, list_dir, get_code_context], callback_handler=None)
    clipped = diff[:MAX_DIFF_CHARS] + ("\n... [diff truncated; read the files for the rest]" if len(diff) > MAX_DIFF_CHARS else "")
    result = await invoke(reviewer,
        f"<issue>\n{title}\n\n{body}\n</issue>\n\n<diff>\n{clipped}\n</diff>\n\nReview this change.")
    usage = getattr(getattr(result, "metrics", None), "accumulated_usage", None) or {}
    counted = new_usage()
    count_usage(counted, usage)         # cached tokens are counted as they are for the coding agent
    return parse_verdict(str(result)), counted
