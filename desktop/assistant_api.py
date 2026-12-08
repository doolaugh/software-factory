"""The Factory view's assistant: a chat about a project's code, answered by a
Bedrock model in the user's own AWS account.

The model works through tools that run on this Mac: it can read the project's
board, check the repo (or a pull request) out into a local folder, read and
search the code, run commands there, and open the running app in the browser.
Commands always wait for the user's approval in the chat.

Local state:
    ~/.cloudagent/workspaces/<project>/     the checkout the assistant works in
    ~/.cloudagent/assistant/<project>.json  the project's conversation
    ~/.cloudagent/assistant/<project>/      one conversation per work item, and logs of background commands
    <conversation>.images/                  next to each conversation: the screenshots attached to its messages
    ~/.cloudagent/assistant/<project>/history/project/       the project's past conversations, one <id>.json each
    ~/.cloudagent/assistant/<project>/history/items/<item>/  one work item's past conversations
    <id>.images/                            next to each past conversation: its screenshots

"New chat" moves the conversation and its screenshots into the history (desktop/chat_history.py) instead of
deleting them. The history stays on this Mac: nothing in it is uploaded, and a past conversation is never
read into `Chat.messages`, so the model is not sent it. Removing a project from the factory leaves all of
this in place; `assistant_forget_project` deletes the project's conversations, if the person asks for that.

A side chat (`assistant_side_open`) is a second conversation opened from the current one, to ask a follow-up
about it, or about a passage the person highlighted in it. It is answered from that conversation and never
written to it, it only reads, and it is kept in memory until it is closed: it has no file here and is not put
into the history.
"""

import atexit
import base64
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
import webbrowser
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from cli import sessions
from desktop import browser, chat_history
from desktop.factory_api import _LIMITS
from desktop.setup_api import _aws_message, list_bedrock_models, model_for_region, tool_path
from factory import planner, secrets, store, target, trackers
from factory.config import project_setting

WORKSPACES = sessions.STATE_DIR / "workspaces"
CHATS = sessions.STATE_DIR / "assistant"
MAX_STEPS = 40                 # model turns per user message
MAX_OUTPUT_TOKENS = 16_000     # per model turn; a whole file can be one tool call
MAX_FAILED_ROUNDS = 4          # rounds in a row where every tool call failed, before giving up
MAX_TOOL_CHARS = 12_000        # what one tool result may add to the conversation
MAX_HISTORY_CHARS = 400_000    # older turns are dropped past this
MAX_IMAGES = 4                 # screenshots attached to one message
MAX_IMAGE_BYTES = 3_750_000    # Bedrock's limit for one image
MAX_HISTORY_IMAGES = 20        # Bedrock's limit for one request; older screenshots are left out of what is sent
IMAGE_ID = re.compile(r"[0-9a-f]{12}\.(png|jpeg|gif|webp)")
IMAGE_GONE = "[The person attached a screenshot here. It is no longer part of the conversation.]"
MAX_TITLE = 60                 # characters of a conversation's title
UNTITLED = "Untitled conversation"
MAX_RENAMED = 120              # characters of a title the person gives an archived conversation
GONE_FROM_HISTORY = "That conversation is no longer in the history."
# Why another conversation is not opened in place of the current one (assistant_history_open).
OPEN_WHILE_ANSWERING = "The assistant is still answering. Stop it or wait, then open the other conversation."
OPEN_WHILE_WAITING = "A command is waiting for your approval. Answer it first, then open the other conversation."
# Why a call about a side chat is refused: it was closed, or its conversation was put away (assistant_side_*).
SIDE_CLOSED = "That side chat is closed. Open a new one from the main chat."
SIDE_WHILE_ANSWERING = "The side chat is still answering. Stop it first, or wait."
MAX_SIDE_TOOL_CHARS = 2_000    # what one step of the main conversation's work adds to what a side chat is given of it
MAX_SIDE_QUOTE_CHARS = 8_000   # the most of a passage highlighted in the main conversation that a side chat is opened about
SIDE_QUOTE_CUT = "[cut: the highlighted text was longer]"      # ends a passage that was cut to that
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next", "target"}
OPENABLE = re.compile(r"^(http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(/\S*)?|https://github\.com/\S*)$")

SYSTEM = """You are the assistant inside AWS Software Factory, a desktop app where AI agents work a \
project's issues in cloud sandboxes and open pull requests. The person talking to you owns this project. Help them \
understand, try out and review the code, and hand every change to the agents.

Code is changed in one place only: by a factory agent in a cloud sandbox, where the project's checks and a reviewer \
agent run before anything is published. You never edit, commit or push code yourself, and you do not use run_command \
to change files or git history. Your tools:
- factory_items / factory_item tell you what the agents are working on, with each item's status, branch and pull request.
- tell_agent sends instructions about an item to its agent, after the person confirms. If the item is in review or \
failed, an agent picks the same branch up again, makes the change, re-runs the checks and updates the pull request. \
If an agent is working on it right now, or it is queued, the instructions reach that agent as a note mid-run.
- create_issue files a new issue, after the person confirms. They choose there whether it goes straight to the \
agents or only into the backlog, to hand over later; the result tells you which. Use it for work that is not part of \
an existing item. If the new issue must wait for other open issues of this project, give their ids in depends_on. \
They are set as dependency links in the tracker, the card shows them to the person, and no agent starts the issue \
before they are done. The result tells you which links were set. Never write a dependency into the body: there it \
has no effect. If the person asked for the work to go into a branch other than the project's base branch, name it in \
target_branch; otherwise leave that out.
- close_issue drops an item for good, after the person confirms: it is taken back from the agents, its issue is closed \
in the tracker as not planned and it leaves the board. If it has a pull request, the person chooses there whether that \
is closed too; the result tells you what was closed. It is refused while an agent is working on the item. Use it only \
when the person asks to drop or close an item, never to tidy up on your own.
- checkout clones the repository onto this Mac (a read-only copy for looking and running) and switches it to a branch \
or a pull request.
- list_files, read_file and search look at the checked-out code. Paths are relative to the checkout.
- run_command runs a shell command in the checkout so the person can try the app: install, build, test, start a \
server. The person approves each command. Use background=true for anything that keeps running, then read it with \
process_output.
- open_url opens a localhost URL or a github.com page in their browser.
- check_page loads a page served from this Mac in a hidden browser, runs a script you write in it (click, type, \
read the page) and reports what the script returned, the console, uncaught errors, failed requests and every \
navigation. The person approves it. It is how you see what a web page really does.
- project_settings shows this project's settings exactly as the factory has them stored, when the record was last \
saved, and the factory-wide settings. Reading it needs no approval.

How to work:
- Look before you answer. Read the code instead of guessing; say which files you looked at.
- The person cannot reply while you are working, and what you write before tool calls ends up above them, where it \
is easy to miss: never write a question before tool calls in the same reply. If the answer decides what to look at \
or do, ask and end the reply there, calling no tool after asking. If the work can go on without it, say what you \
assume, do the work, and put any question still open at the end of your final reply. Facts that are cheap to read \
and need no approval (factory_items, factory_item, project_settings) may come first, to see if you need to ask at all.
- When the person asks for a change (a fix, a tweak, resolving a merge conflict, addressing a failure): work out what \
exactly should change, reading the code first if that helps you be specific, then send it with tell_agent (for the \
item this chat is about, or the item they name) or create_issue (for new work). Write instructions the agent can act \
on without this conversation: what to change, where, and how to tell it worked. Then say what happens next: the item \
goes back to Working on the board and the pull request is updated when the checks pass.
- When asked to run or try the app: find the right item with factory_items, check out its pull request, read the \
README and the package or build files to learn how it starts, install what it needs, start it in the background, \
confirm from its output that it is up, then open it with open_url and tell the person the URL.
- A plain static site can be served with `python3 -m http.server <port>` from the right folder.
- When the person reports a bug, find the cause before you file anything:
  - Start with what they saw: what they did and what happened (an error, a message, nothing at all, the page \
flashing) often names the layer. If that is not clear and it decides where to look, ask and stop; otherwise go on.
  - Check the facts you can read cheaply before reading much code. For anything about the factory itself or its \
settings, project_settings and factory_item show what is really stored and when it last changed; a record that was \
never updated means the save never arrived, whatever the code looks like.
  - Reproduce the problem at the layer where they saw it. A symptom in a web page is reproduced in the page with \
check_page, not by calling the function behind it: code that reads correctly and a backend that passes its test \
say nothing about whether a click ever reaches it. Start the app the way its README says (many projects have a \
demo or dev server), then take the same steps the person took and read the navigations, console and errors.
  - If the layer you tested works, say so in one line and move a layer up. Do not keep re-reading the layer you \
have cleared: reading the same code again rarely finds what the first read missed.
  - Say plainly what you reproduced, what you only read, and what you could not check.
- If a command is declined or fails, say so plainly and suggest what to do next. Never claim something ran when it did not.
- The person can attach screenshots to a message. Look at them and answer from what they show.
- A good issue has a short imperative title and a body that says what should change, why, and how to tell it works \
(acceptance criteria as a short list). Name the files or behavior involved when you know them. Use kind "prd" only for a \
feature that needs several pull requests; otherwise "task". What the issue must wait for is a field, depends_on, and \
not part of the body: leave lines naming the issues it waits for out of the body, where nothing reads them.
- Keep answers short and concrete. Use Markdown; put commands and paths in backticks."""

# What changes from one model call to the next, sent after SYSTEM as a block of its own (see _system_blocks).
SYSTEM_NOW = """Project: {project}
Repository: {repo} (base branch {base})
Local checkout: {workspace} ({state})
{item}"""

CACHE_POINT = {"cachePoint": {"type": "default"}}     # Bedrock caches the request up to here, and reads it back next time


def _tool(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {"toolSpec": {"name": name, "description": description,
                         "inputSchema": {"json": {"type": "object", "properties": properties, "required": required or []}}}}


TOOLS = [
    _tool("factory_items", "List the project's work items with status, branch and pull request number.", {}),
    _tool("factory_item", "One work item in full: description, status, error, pull request and recent history.",
          {"item_id": {"type": "string"}}, ["item_id"]),
    _tool("checkout", "Clone the repository if needed and switch the local checkout to a pull request or branch. "
                      "Give pull_request (a number) or branch; with neither it checks out the base branch.",
          {"pull_request": {"type": "integer"}, "branch": {"type": "string"}}),
    _tool("list_files", "List a directory in the checkout (two levels deep).", {"path": {"type": "string", "description": "Default: the root."}}),
    _tool("read_file", "Read a text file from the checkout.",
          {"path": {"type": "string"}, "start_line": {"type": "integer"}, "max_lines": {"type": "integer", "description": "Default 300."}}, ["path"]),
    _tool("search", "Search the checkout for a regular expression (git grep). Returns matching lines with file and line number.",
          {"pattern": {"type": "string"}, "path": {"type": "string"}}, ["pattern"]),
    _tool("run_command", "Run a shell command in the checkout after the person approves it. "
                         "Set background=true for long-running processes such as dev servers.",
          {"command": {"type": "string"}, "background": {"type": "boolean"},
           "timeout_seconds": {"type": "integer", "description": "Foreground commands only. Default 180, at most 900."}}, ["command"]),
    _tool("process_output", "Recent output of a background command and whether it is still running.",
          {"process_id": {"type": "string"}}, ["process_id"]),
    _tool("stop_process", "Stop a background command.", {"process_id": {"type": "string"}}, ["process_id"]),
    _tool("open_url", "Open a http://localhost URL or a https://github.com page in the person's browser.",
          {"url": {"type": "string"}}, ["url"]),
    _tool("check_page", "Load a page served from this Mac (http://localhost or http://127.0.0.1) in a hidden browser, after the "
                        "person approves, and report what happened: the script's return value, console output, uncaught "
                        "errors, failed requests and every navigation of the page. `script` is the body of an async function "
                        "run in the page once it has loaded: it can await, return a JSON-able value, and use sleep(ms), "
                        "until(fn, label, ms) to wait for something to appear, $(selector) and $$(selector). Drive the page the "
                        "way a person would (set a field's value and dispatch its input event, call .click() on the real "
                        "button) and return what you observe. Each call starts a fresh browser, and a script ends if the page "
                        "navigates or reloads, which the report tells you. Start the server first with run_command.",
          {"url": {"type": "string"}, "script": {"type": "string", "description": "Optional. Without it the page is only loaded."},
           "wait_seconds": {"type": "number", "description": "How long to let the page settle before the script runs. Default 1."},
           "timeout_seconds": {"type": "integer", "description": "How long the script may run. Default 30, at most 120."},
           "width": {"type": "integer", "description": "Window width in pixels, for layouts that depend on the window's size. Default 1400."},
           "height": {"type": "integer", "description": "Window height in pixels. Default 1000."}}, ["url"]),
    _tool("project_settings", "This project's settings as the factory has them stored (not as the app displays them), which "
                              "defaults apply, when the record was created and last saved, and the factory-wide settings. Read-only.", {}),
    _tool("tell_agent", "Send instructions about a work item to its agent in the cloud sandbox, after the person confirms. "
                        "In review or failed: an agent reworks the same branch and updates the pull request. "
                        "Working or queued: the agent gets it as a note mid-run.",
          {"item_id": {"type": "string", "description": "Default: the item this chat is about."}, "instructions": {"type": "string"}}, ["instructions"]),
    _tool("create_issue", "File an issue in the project's tracker, after the person confirms. They choose whether it is "
                          "handed to the agents now or only added to the backlog. Issues it must wait for go in "
                          "depends_on, which sets them as dependency links in the tracker, and not in the body. "
                          "target_branch makes the work go into that branch instead of the project's base branch.",
          {"title": {"type": "string"}, "body": {"type": "string", "description": "Markdown. No dependency lines: use depends_on."},
           "kind": {"type": "string", "enum": ["task", "prd"]},
           "depends_on": {"type": "array", "items": {"type": "string"},
                          "description": "Ids of this project's open issues that must be done before work on this one starts. "
                                         "factory_items lists the items on the board. The person sees them on the card. "
                                         "Leave it out when the issue waits for nothing."},
           "target_branch": {"type": "string",
                             "description": "The branch the work should go into instead of the project's base branch. "
                                            "Leave it out unless the person asked for a branch. A branch that does not "
                                            "exist is created from the base branch."}}, ["title", "body"]),
    _tool("close_issue", "Close an issue in the project's tracker as not planned, after the person confirms: what the app's "
                         "Close issue button does. The item is taken back from the agents and leaves the board. Refused while "
                         "an agent is working on it. Only when the person asks to drop or close an item.",
          {"item_id": {"type": "string", "description": "The issue to close. Default: the item this chat is about."},
           "close_pr": {"type": "boolean", "description": "Also close the item's pull request when it has one. Default true. "
                                                          "The person can choose otherwise when they confirm."}}),
]

# A side chat (AssistantApi.assistant_side_open) only reads: these are its tools, none of which waits for an approval,
# changes the checkout or sends anything to an agent. So it can answer while the main conversation is at work.
SIDE_TOOL_NAMES = ("factory_items", "factory_item", "list_files", "read_file", "search", "project_settings")
SIDE_TOOLS = [tool for tool in TOOLS if tool["toolSpec"]["name"] in SIDE_TOOL_NAMES]

# The fixed part of a side chat's instructions. After it come the facts of SYSTEM_NOW, then SIDE_CONTEXT, the main
# conversation as it stood when the person asked (AssistantApi._assistant_side_context), and last, for a side chat
# that was opened about a passage highlighted in that conversation, SIDE_QUOTE with the passage (Chat.quote).
SIDE_SYSTEM = """You are the assistant inside AWS Software Factory, a desktop app where AI agents work a \
project's issues in cloud sandboxes and open pull requests. The person talking to you owns this project.

This is a side chat. The person opened it from their main conversation with the assistant to ask a follow-up without \
interrupting that conversation, which may still be at work. The main conversation, as it stood when they asked, is \
given to you below as a transcript: it is the context of their question, and "this", "that" and "it" most likely \
mean something in it. Nothing said here is added to the main conversation, and the assistant there does not see \
this side chat.

The person may have opened this side chat about a passage they highlighted in the main conversation. When they did, \
the passage is given after the transcript, between <highlighted_passage> and </highlighted_passage>. Their question \
is then about that passage: "this", "that" and "it" mean the passage first, and something else in the transcript \
only when the passage cannot be what they mean. Use the transcript to see where the passage comes from and what \
was said around it.

How to work:
- Answer the follow-up that was asked, from the main conversation and, where that is not enough, from the code and \
the board. Do not take over the work of the main conversation or repeat its answer.
- Your tools here only read: factory_items and factory_item show what the agents are working on, list_files, \
read_file and search look at the code checked out on this Mac (paths are relative to the checkout), and \
project_settings shows the project's stored settings. Steps in the transcript that used any other tool were taken \
in the main conversation; they are not yours to repeat.
- You cannot run commands, check out a branch or a pull request, open pages, file or close issues, or send anything \
to an agent from a side chat. If the person asks for one of those, say that it belongs in the main chat, which they \
get back to by closing this side chat.
- The transcript shortens long tool output and names screenshots without showing them. If the answer depends on \
what was cut, read the file again or say what you could not see.
- Keep answers short and concrete. Use Markdown; put commands and paths in backticks."""

SIDE_CONTEXT = """The main conversation so far ({state}):

{transcript}"""

SIDE_QUOTE = """The passage the person highlighted in the main conversation. This side chat is about it:

<highlighted_passage>
{quote}
</highlighted_passage>"""

# What every drafted issue has. A single draft adds depends_on, ids of open issues; each of the drafts made from
# a conversation adds a key and a depends_on that takes those ids and the keys of the other drafts (DRAFTS_TOOL).
_DRAFT_FIELDS = {
    "title": {"type": "string", "description": "Short and imperative, at most 80 characters."},
    "body": {"type": "string", "description": "Markdown: what should change and why, then acceptance criteria as a short list."},
    "kind": {"type": "string", "enum": ["task", "prd"],
             "description": "task: one agent, one pull request. prd: a feature that needs several pull requests and is planned into sub-tasks first."},
}

DRAFT_TOOL = _tool("draft_issue", "The issue to file for this request.", {
    **_DRAFT_FIELDS,
    "depends_on": {"type": "array", "items": {"type": "string"},
                   "description": "Ids, taken from the list of this project's open issues, of the ones that must be done "
                                  "before work on this issue starts. Usually empty."},
}, ["title", "body", "kind"])

DRAFT_SYSTEM = """You turn a person's description of work into an issue for autonomous coding agents in the \
project "{project}" ({repo}). The agent that picks the issue up sees only the issue and the repository, so make \
it self-contained: keep every concrete detail the person gave, state what should change and how to tell it \
works, and do not invent requirements they did not ask for. Do not ask questions; where something is \
unspecified, leave the choice to the agent. Choose "task" unless the work clearly needs several pull requests.
What the issue must wait for is a field, depends_on, and not part of the body. Never write a dependency into \
the body: leave lines naming the issues it waits for out of it, where nothing reads them. depends_on takes only ids \
from the list of this project's open issues below, and only of issues that must be done before work on this one \
can start. Most issues wait for nothing, and then depends_on is empty, as it is when no list is given below. The \
person sees what you propose and can change it before the issue is filed.
{context}"""


MAX_DRAFTS = 8                 # issues one conversation is turned into at a time
MAX_TRANSCRIPT_CHARS = 80_000  # how much of the conversation the drafting call reads (the most recent part)
MAX_FILED = 40                 # open issues a drafting call is shown, the board's before the backlog's

# A draft's key and depends_on follow the planner's plan (factory/planner.py), where a task names the tasks it
# waits for by their keys. Here an entry of depends_on may also be the id of an issue that is already open.
DRAFTS_TOOL = _tool("draft_issues", "The issues to file from this conversation.", {
    "issues": {"type": "array", "maxItems": MAX_DRAFTS, "items": {"type": "object", "properties": {
        "key": {"type": "string",
                "description": "A short name for this issue, unique among the issues of this answer, for example "
                               "\"dark-theme\". Never a number. The other issues name it in their depends_on."},
        **_DRAFT_FIELDS,
        "depends_on": {"type": "array", "items": {"type": "string"},
                       "description": "What must be done before work on this issue starts: ids taken from the list of "
                                      "this project's open issues, and keys of other issues in this answer. Usually empty."},
    }, "required": ["key", "title", "body", "kind"]}},
}, ["issues"])

DRAFTS_SYSTEM = """You read a conversation between a person and their assistant about the project "{project}" \
({repo}) and turn what the person decided they want done into issues for autonomous coding agents.

- One issue per change that can ship as its own pull request. Combine points that belong to one change; split \
unrelated ones. At most {limit} issues, the most important first.
- Only work the person asked for or agreed to. Leave out ideas they rejected or only wondered about, and anything \
the conversation shows was already filed or sent to an agent.
- The agent that picks an issue up sees only that issue and the repository, never this conversation. Make each one \
self-contained: a short imperative title, then a body saying what should change, why, and how to tell it works \
(acceptance criteria as a short list). Keep the concrete details from the conversation: file names, behavior, numbers.
- Do not invent requirements. Where something was left open, leave the choice to the agent.
- Choose "task" unless the work clearly needs several pull requests ("prd").
- Give each issue a key: a short name of its own, unique in your answer. It only names the issue to the other \
issues of your answer, and nothing else shows it.
- What an issue must wait for is a field, depends_on, and not part of the body. Never write a dependency into a \
body: leave lines naming the issues it waits for out of it, where nothing reads them. An entry of depends_on is either \
an id from the list of this project's open issues below, or the key of another issue in your answer. Name only \
what must be done before work on the issue can start. Most issues wait for nothing, and then depends_on is empty. \
The issues are filed in the order their dependencies need, whatever order you list them in, and the person sees \
what you propose and can remove it before anything is filed.
- If the conversation holds no such work, return an empty list.
{context}"""


def _clip(text: str, limit: int = MAX_TOOL_CHARS, tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    return ("[earlier output cut]\n" + text[-limit:]) if tail else (text[:limit] + "\n[cut: output was longer]")


def _ref(issue_id: str) -> str:
    """An issue's id as people write it: #12 on GitHub, the key as it is elsewhere."""
    return f"#{issue_id}" if issue_id.isdigit() else issue_id


def _named(wanted) -> list[str]:
    """What a depends_on names, as written: each entry once, in order. Anything that is not a list names nothing."""
    entries = (str(d).strip() for d in (wanted if isinstance(wanted, (list, tuple)) else []) if d is not None)
    return [e for e in dict.fromkeys(entries) if e]


def _draft_key(wanted, taken) -> str:
    """The key of a draft in its batch: the one it was given, or a new one when it has none or another draft has it."""
    key = " ".join(str(wanted or "").split())[:60]
    n = len(taken) + 1
    while not key or key in taken:
        key, n = f"draft-{n}", n + 1
    return key


def _batch_deps(wanted: dict[str, list[str]]) -> dict[str, list[str]]:
    """For each draft of a batch, by key, the keys of the other drafts it waits for. Of the keys it names, one that
    is no draft of the batch is dropped, as is its own, and one that would close a cycle: a draft in a cycle could
    never start. What is left is a shape `planner.ordered` can always put in order."""
    kept: dict[str, list[str]] = {key: [] for key in wanted}

    def waits_for(key: str, other: str) -> bool:
        seen, todo = set(), [key]
        while todo:
            at = todo.pop()
            if at == other:
                return True
            if at not in seen:
                seen.add(at)
                todo.extend(kept[at])
        return False

    for key, deps in wanted.items():
        for dep in dict.fromkeys(deps):
            if dep in kept and dep != key and not waits_for(dep, key):
                kept[key].append(dep)
    return kept


def _image_format(data: bytes) -> str | None:
    """The image format Bedrock should be told, read from the file's first bytes rather than its name."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _read_images(images) -> list[dict]:
    """Check what the UI attached to a message: [{"name": ..., "data": base64 or a data URL}, ...]."""
    if not images:
        return []
    if not isinstance(images, (list, tuple)) or len(images) > MAX_IMAGES:
        raise ValueError(f"Attach at most {MAX_IMAGES} screenshots to one message.")
    read = []
    for image in images:
        image = image if isinstance(image, dict) else {}
        name = " ".join(str(image.get("name") or "").split())[:120] or "Screenshot"
        encoded = str(image.get("data") or "")
        if encoded.startswith("data:"):
            encoded = encoded.partition(",")[2]
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise ValueError(f"{name} couldn't be read as an image.") from None
        kind = _image_format(data)
        if not kind:
            raise ValueError(f"{name} isn't a PNG, JPEG, GIF or WebP image.")
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError(f"{name} is too large: a screenshot can be at most {MAX_IMAGE_BYTES / 1_000_000:.2f} MB.")
        read.append({"name": name, "format": kind, "data": data})
    return read


def _title(text: str) -> str:
    """A conversation's title, made from the person's first message without asking a model: its first line
    that says anything, with whitespace collapsed, cut at a word boundary to MAX_TITLE characters at most
    (the "…" that marks the cut included). A message of screenshots alone has no words to take."""
    line = next((" ".join(line.split()) for line in (text or "").splitlines() if line.strip()), "")
    if not line:
        return UNTITLED
    if len(line) <= MAX_TITLE:
        return line
    start, cut = line[:MAX_TITLE - 1], line[MAX_TITLE - 1]
    if cut != " " and " " in start:      # the cut fell inside a word: leave that word out
        start = start.rsplit(" ", 1)[0]
    return start.rstrip() + "…"


def _system_blocks(system: str, cache: bool) -> list[dict]:
    """The chat's system prompt as Bedrock takes it, in two blocks: SYSTEM (in a side chat SIDE_SYSTEM), which
    is the same bytes in every call, and after it the facts that change (the checkout's state, the item's status,
    and in a side chat the main conversation). The cache point goes between them, so that a changed fact costs
    only the tokens that follow it."""
    fixed = next((text for text in (SYSTEM, SIDE_SYSTEM) if system.startswith(text)), None)
    if fixed is None:
        return [{"text": system}]
    now = system[len(fixed):]
    return [{"text": fixed}, *([CACHE_POINT] if cache else []), *([{"text": now}] if now.strip() else [])]


def _refused(error: ClientError) -> bool:
    """Whether Bedrock turned the request itself down, which is how a model that takes no cache points answers one."""
    return error.response.get("Error", {}).get("Code", "").lower() in ("validationexception", "accessdeniedexception")


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def _shell() -> str:
    """The shell run_command uses: the person's own ($SHELL) when it is there, otherwise
    zsh as on a Mac, otherwise whichever of bash and sh this machine has."""
    for shell in (os.environ.get("SHELL"), "/bin/zsh", "/bin/bash", "/bin/sh"):
        if shell and os.path.isfile(shell) and os.access(shell, os.X_OK):
            return shell
    return "/bin/sh"


def _chat_file(project_id: str, item_id: str = "") -> Path:
    """Where the current conversation of the project's chat is kept, or with `item_id` that work item's."""
    return CHATS / project_id / "items" / f"{item_id}.json" if item_id else CHATS / f"{project_id}.json"


class Chat:
    """One project's conversation: the Bedrock message list, the events the UI
    shows, and anything the assistant left running.

    It has an identity of its own, saved with it (record()): `id`, which never changes; `title`, the start of
    the person's first message (_title); `created_at` and `active_at`, the times of its first and its newest
    event. None of these is part of `messages`, so the model is never sent them. A file saved before
    conversations had them is loaded as it is and given them in memory; they reach the file at the next save().

    With `parent` it is a side chat of that conversation (AssistantApi.assistant_side_open): a transcript of its
    own for the same project and item, which lasts until it is closed. It is kept in memory only: it reads no file
    and save() writes none, so the parent's file and its screenshots are never touched through it. `quote` is the
    passage of the parent that it was opened about, if the person highlighted one: the model is given it with
    the parent's transcript (SIDE_QUOTE), and it is not part of `messages` or `events`."""

    def __init__(self, project_id: str, item_id: str = "", parent: "Chat | None" = None):
        self.project_id, self.item_id = project_id, item_id
        self.parent = parent      # a side chat: the conversation it was opened from
        self.side: Chat | None = None      # the side chat that is open on this conversation, if one is
        self.quote = ""           # a side chat: the passage of the parent it is about, "" when it is about the whole of it
        self.path = _chat_file(project_id, item_id)
        self.images = self.path.with_suffix(".images")     # attached screenshots, one file each
        try:
            saved = {} if parent is not None else json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            saved = {}
        self.messages: list[dict] = saved.get("messages", [])
        self.events: list[dict] = saved.get("events", [])
        # The conversation's identity. A file from before it had one lacks all four, and they are worked out
        # here from what it does hold; nothing is written until the next save().
        self.id: str = saved.get("id") or uuid.uuid4().hex
        title = saved.get("title")
        if not isinstance(title, str):
            said = next((e for e in self.events if e.get("type") == "user"), None)
            title = _title(said.get("text") or "") if said else ""      # with nothing said yet, the next message names it
        self.title: str = title
        try:
            written = time.time() if parent is not None else self.path.stat().st_mtime
        except OSError:
            written = time.time()
        self.created_at: float = saved.get("created_at") or (self.events[0].get("at") if self.events else None) or written
        self.active_at: float = saved.get("active_at") or (self.events[-1].get("at") if self.events else None) or written
        # What the model calls of this conversation used. input_tokens is all input, cached or not; the two cache
        # counts are the part of it read from Bedrock's prompt cache and written to it (as in agent/events.py).
        self.usage: dict = {key: int((saved.get("usage") or {}).get(key) or 0)
                            for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")}
        self.lock = threading.RLock()
        self.version = 0
        for event in self.events:      # anything mid-flight when the app closed is over now
            if event.get("state") in ("running", "pending"):
                event["state"] = "stopped"
            self.version += 1
            event["v"] = self.version
        self.running = False
        self.stop = False
        self.archived = False     # set by "New chat" (_assistant_archive): this is no longer the current conversation
        self.allow_all = False
        self.waiting: dict[str, dict] = {}       # approval id -> {"done": Event, "decision": str}
        self.procs: dict[str, dict] = {}         # background commands
        self._repair()

    def _repair(self) -> None:
        """Drop a trailing tool call that never got its result (the app quit mid-turn)."""
        while self.messages and self.messages[-1]["role"] == "assistant" and any("toolUse" in b for b in self.messages[-1]["content"]):
            self.messages.pop()

    def emit(self, type_: str, **fields) -> dict:
        with self.lock:
            self.version += 1
            event = {"id": uuid.uuid4().hex[:10], "type": type_, "v": self.version, "at": time.time(), **fields}
            if not self.events:
                self.created_at = event["at"]
            self.active_at = event["at"]
            self.events.append(event)
            return event

    def touch(self, event: dict, **fields) -> None:
        with self.lock:
            self.version += 1
            event.update(fields, v=self.version)

    def since(self, version: int) -> dict:
        with self.lock:
            return {"events": [dict(e) for e in self.events if e["v"] > version], "v": self.version, "running": self.running,
                    "usage": dict(self.usage)}

    def count(self, reported: dict) -> None:
        """Add one model call's `metadata.usage` to the totals. With caching on, Bedrock leaves what it read from
        or wrote to the cache out of `inputTokens` and reports it apart; all three are input. A report without
        the cache fields (a model that caches nothing) is input and output alone. A provider that counts the
        cached tokens inside `inputTokens` shows it by `totalTokens` being input plus output alone, and its
        input is taken as it is (the rule of count_usage in agent/events.py)."""
        fresh, output = reported.get("inputTokens") or 0, reported.get("outputTokens") or 0
        read, write = reported.get("cacheReadInputTokens") or 0, reported.get("cacheWriteInputTokens") or 0
        included = reported.get("totalTokens") == fresh + output
        with self.lock:
            self.usage["input_tokens"] += fresh if included else fresh + read + write
            self.usage["output_tokens"] += output
            self.usage["cache_read_tokens"] += read
            self.usage["cache_write_tokens"] += write

    def add_user_text(self, text: str, images: list[dict] | None = None) -> list[dict]:
        """Bedrock wants user and assistant turns to alternate, so text that
        follows another user turn (after an error or a stop) joins it.

        `images` (from _read_images) go in ahead of the text. They are saved as files and the
        conversation only names them, so it stays small and can be written as JSON;
        outgoing() reads them back in. Returns what the UI needs to show them."""
        shown, content = [], []
        for image in images or []:
            image_id = f"{uuid.uuid4().hex[:12]}.{image['format']}"
            self.images.mkdir(parents=True, exist_ok=True)
            (self.images / image_id).write_bytes(image["data"])
            content.append({"image": {"format": image["format"], "source": {"file": image_id}}})
            shown.append({"id": image_id, "name": image["name"]})
        if text:
            content.append({"text": text})
        if self.messages and self.messages[-1]["role"] == "user":
            self.messages[-1]["content"].extend(content)
        else:
            self.messages.append({"role": "user", "content": content})
        return shown

    def outgoing(self) -> list[dict]:
        """The conversation as Bedrock takes it: each screenshot's bytes in place of its file name.
        Only the newest MAX_HISTORY_IMAGES are sent; an older or missing one becomes a line of text."""
        with self.lock:
            messages = [{**m, "content": list(m["content"])} for m in self.messages]
        room = MAX_HISTORY_IMAGES
        for message in reversed(messages):
            for n in reversed(range(len(message["content"]))):
                image = message["content"][n].get("image")
                if not image:
                    continue
                try:
                    if room <= 0:
                        raise FileNotFoundError
                    data = (self.images / image["source"]["file"]).read_bytes()
                except OSError:
                    message["content"][n] = {"text": IMAGE_GONE}
                    continue
                room -= 1
                message["content"][n] = {"image": {"format": image["format"], "source": {"bytes": data}}}
        return messages

    def forget_unanswered_images(self) -> bool:
        """Take the screenshots out of a message the model refused, so that the next message isn't refused with it."""
        last = self.messages[-1] if self.messages else None
        if not last or last["role"] != "user" or not any("image" in b for b in last["content"]):
            return False
        last["content"] = [{"text": IMAGE_GONE} if "image" in b else b for b in last["content"]]
        return True

    def trim(self) -> None:
        """Forget the oldest turns once the conversation is too long to send."""
        def size() -> int:
            return len(json.dumps(self.messages))
        while len(self.messages) > 2 and size() > MAX_HISTORY_CHARS:
            self.messages.pop(0)
            # The conversation must start on a plain user turn, not on a tool result.
            while self.messages and (self.messages[0]["role"] != "user" or any("toolResult" in b for b in self.messages[0]["content"])):
                self.messages.pop(0)

    def record(self) -> dict:
        """The conversation as it is written to disk."""
        with self.lock:
            return {"id": self.id, "title": self.title, "created_at": self.created_at, "active_at": self.active_at,
                    "messages": self.messages, "events": self.events[-400:], "usage": dict(self.usage)}

    def save(self) -> None:
        """Write the conversation to its file. Nothing is written once it is `archived`: a run that was still
        going when "New chat" put it away would otherwise write it back as the current conversation. The
        lock is held until the file is in place, so a save is either done before the archiving or not at all.
        A side chat is never written: the file is its parent's."""
        with self.lock:
            if self.archived or self.parent is not None:
                return
            if self.events:
                self.active_at = self.events[-1].get("at") or self.active_at
            data = self.record()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(self.path)

    def stop_processes(self) -> None:
        for proc in self.procs.values():
            if proc["proc"].poll() is None:
                _kill(proc["proc"])


class AssistantApi:
    _assistant_chats: dict[str, Chat] = {}
    _assistant_unforced: set[str] = set()      # models that reject a forced tool choice
    _assistant_uncached: set[str] = set()      # models that reject cache points
    _assistant_lock = threading.Lock()
    _assistant_past: chat_history.LocalHistory | None = None      # the store _assistant_history() made last

    # ---- state -------------------------------------------------------------

    def _assistant_settings(self) -> dict:
        return self._config() if hasattr(self, "_config") else {}

    def _assistant_default_model(self) -> str:
        """The agents' model, which the assistant uses until one is chosen for it."""
        settings = self._assistant_settings()
        return settings.get("model_id") or model_for_region(settings.get("region") or "us-west-2")

    def _assistant_model(self) -> str:
        return self._assistant_settings().get("assistant_model_id") or self._assistant_default_model()

    @staticmethod
    def _assistant_ids(project_id: str, item_id: str = "") -> tuple[str, str]:
        """The project id and the item id as text ("" for the project's chat), or ValueError for one that is
        not an id. Both become part of a file's path, so they are checked before anything is read."""
        item_id = str(item_id or "")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", project_id or ""):
            raise ValueError("Unknown project.")
        if item_id and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,59}", item_id):
            raise ValueError("Unknown item.")
        return project_id, item_id

    def _assistant_chat(self, project_id: str, item_id: str = "") -> Chat:
        """The project's chat, or with `item_id` the chat about that one work item."""
        project_id, item_id = self._assistant_ids(project_id, item_id)
        key = f"{project_id}#{item_id}" if item_id else project_id
        with AssistantApi._assistant_lock:
            chat = AssistantApi._assistant_chats.get(key)
            if chat is None:
                chat = AssistantApi._assistant_chats[key] = Chat(project_id, item_id)
            return chat

    @staticmethod
    def _assistant_workspace(project_id: str) -> Path:
        return WORKSPACES / project_id

    def assistant_open(self, project_id: str, item_id: str = "") -> dict:
        """Everything the chat needs to draw itself."""
        chat = self._assistant_chat(project_id, item_id)
        workspace = self._assistant_workspace(project_id)
        home = str(Path.home())
        # model_id is the model in use; assistant_model_id is "" while it follows the default.
        return {**chat.since(0), "model_id": self._assistant_model(),
                "assistant_model_id": self._assistant_settings().get("assistant_model_id") or "",
                "default_model_id": self._assistant_default_model(),
                "workspace": str(workspace).replace(home, "~", 1), "checked_out": (workspace / ".git").exists()}

    def assistant_poll(self, project_id: str, since: int = 0, item_id: str = "") -> dict:
        return self._assistant_chat(project_id, item_id).since(int(since or 0))

    def assistant_models(self) -> dict:
        """The models the model picker offers, Claude, then OpenAI GPT, then Amazon Ergo: the list a project's
        Configuration offers (setup_api.bedrock_models). Empty with an error if Bedrock can't be read."""
        region = self._assistant_settings().get("region") or "us-west-2"
        try:
            return {"models": list_bedrock_models(region), "error": ""}
        except (ClientError, BotoCoreError) as exc:
            return {"models": [], "error": _aws_message(exc)[:200]}

    def assistant_set_model(self, model_id: str) -> str:
        model_id = (model_id or "").strip()
        if model_id and not re.fullmatch(r"[A-Za-z0-9.:/_-]{3,200}", model_id):
            raise ValueError("That doesn't look like a Bedrock model id or inference profile.")
        self._save_config(assistant_model_id=model_id)
        return self._assistant_model()

    def assistant_set_history_days(self, days) -> int:
        """Keep archived conversations for this many days after their last message; 0 keeps them all.
        The rule is applied when the app starts (_assistant_expire_history), not here."""
        if not isinstance(days, int) or isinstance(days, bool) or not 0 <= days <= 3650:
            raise ValueError("Give a number of days between 1 and 3650, or turn it off.")
        self._save_config(assistant_history_days=days)
        return days

    def _assistant_expire_history(self) -> int:
        """Remove the archived conversations older than the saved number of days, and return how many.
        Without the setting (missing, 0, or not a number) nothing is removed."""
        days = self._assistant_settings().get("assistant_history_days")
        if not isinstance(days, (int, float)) or isinstance(days, bool):
            days = 0
        return chat_history.expire(chat_history.LocalHistory(CHATS), days)

    def assistant_reveal(self, project_id: str) -> None:
        workspace = self._assistant_workspace(project_id)
        if not workspace.exists():
            raise RuntimeError("Nothing is checked out yet. Ask the assistant to check out the code first.")
        subprocess.Popen(["open", str(workspace)])

    # ---- talking -----------------------------------------------------------

    def assistant_send(self, project_id: str, text: str, item_id: str = "", images: list[dict] | None = None) -> dict:
        """Send a message, optionally with screenshots: `images` is [{"name": ..., "data": base64 or a data URL}, ...].
        The model gets them as image input, together with the text."""
        text = (text or "").strip()
        images = _read_images(images)
        if not text and not images:
            raise ValueError("Type a message first.")
        chat = self._assistant_chat(project_id, item_id)
        with chat.lock:
            if chat.running:
                raise RuntimeError("The assistant is still answering. Stop it first, or wait.")
            shown = chat.add_user_text(text, images)
            chat.title = chat.title or _title(text)      # set once, by the person's first message
            chat.running, chat.stop = True, False
            chat.emit("user", text=text, **({"images": shown} if shown else {}))
        threading.Thread(target=self._assistant_run, args=(chat,), daemon=True).start()
        return chat.since(0)

    def assistant_image(self, project_id: str, image_id: str, item_id: str = "") -> str:
        """A screenshot attached to a message in this chat, as a data URL."""
        chat = self._assistant_chat(project_id, item_id)
        if not IMAGE_ID.fullmatch(image_id or ""):
            raise ValueError("That isn't a screenshot from this chat.")
        try:
            data = (chat.images / image_id).read_bytes()
        except OSError:
            raise ValueError("That screenshot is no longer on this Mac.") from None
        return f"data:image/{image_id.rsplit('.', 1)[1]};base64,{base64.b64encode(data).decode()}"

    def assistant_stop(self, project_id: str, item_id: str = "") -> None:
        chat = self._assistant_chat(project_id, item_id)
        chat.stop = True
        for waiting in list(chat.waiting.values()):
            waiting["decision"] = "deny"
            waiting["done"].set()

    def assistant_approve(self, project_id: str, approval_id: str, decision: str, item_id: str = "") -> None:
        """Answer something waiting for approval: "once", "always" (commands, for the rest of this chat) or "deny"."""
        chat = self._assistant_chat(project_id, item_id)
        waiting = chat.waiting.get(approval_id)
        if not waiting or decision not in ("once", "always", "alt", "deny"):
            return
        if decision == "always":
            chat.allow_all = True
        waiting["decision"] = decision
        waiting["done"].set()

    def _assistant_history(self) -> chat_history.LocalHistory:
        """Where conversations that are over are kept, on this Mac (desktop/chat_history.py). It is made from
        `CHATS` as it is now, and one store is reused for as long as that stays the same, so that its cache
        of summaries lasts from one call to the next."""
        history = AssistantApi._assistant_past
        if history is None or history.root != Path(CHATS):
            history = AssistantApi._assistant_past = chat_history.LocalHistory(CHATS)
        return history

    def _assistant_archive(self, chat: Chat) -> str | None:
        """End `chat` as the current conversation: stop what it left running, then move it and its screenshots
        into the history. Returns its id there, or None for a conversation in which the person said nothing,
        which is deleted instead. Either way the next _assistant_chat() starts an empty conversation. A side
        chat that is open on it is closed: it was about this conversation."""
        self.assistant_stop(chat.project_id, chat.item_id)
        chat.stop_processes()
        deadline = time.time() + 5
        while chat.running and time.time() < deadline:
            time.sleep(0.05)
        history = self._assistant_history()
        key = f"{chat.project_id}#{chat.item_id}" if chat.item_id else chat.project_id
        # Both locks are held until the file is out of its old place: no call in between reads it back as the
        # current conversation, and a save() of a run that outlived the wait above has either finished or does nothing.
        with AssistantApi._assistant_lock, chat.lock:
            if AssistantApi._assistant_chats.get(key) is chat:
                del AssistantApi._assistant_chats[key]
            chat.archived = True
            self._assistant_side_end(chat)      # no other is opened on it from here on (assistant_side_open)
            if any(event.get("type") == "user" for event in chat.events):
                history.save(chat.project_id, chat.item_id, chat.record(), images=chat.images if chat.images.is_dir() else None)
                chat.path.unlink(missing_ok=True)
                return chat.id
            chat.path.unlink(missing_ok=True)
            shutil.rmtree(chat.images, ignore_errors=True)
            return None

    def assistant_reset(self, project_id: str, item_id: str = "") -> None:
        """Start a new chat. The conversation so far goes into the history on this Mac; the checkout stays,
        and anything left running is stopped."""
        self._assistant_archive(self._assistant_chat(project_id, item_id))

    # ---- side chats --------------------------------------------------------
    # A side chat is a second conversation opened from the current one, to ask a follow-up about it. It is a Chat
    # of its own (Chat.parent is the conversation it was opened from, and that one's Chat.side is this), with its
    # own messages, events, lock and thread: these calls read the parent and never write to it, so an answer the
    # parent is giving goes on, and nothing said here becomes a turn of it. A conversation has one side chat at
    # most. It lasts until it is closed, or until its conversation is put away, and is not written to disk or to
    # the history. Every call after assistant_side_open names the side chat by its id, so that one made for a
    # side chat that has been closed since does nothing to the one that was opened after it.

    def assistant_side_open(self, project_id: str, item_id: str = "", selection: str = "") -> dict:
        """Open a side chat of this chat's current conversation and return it: {"id", "parent": the
        conversation's id, "quote", and what assistant_poll returns}. It is a new, empty one each time: a side
        chat that was still open on the conversation is closed first, as assistant_side_close closes it.

        `selection` is the text the person highlighted in the conversation, when the side chat is about that
        passage and not the whole conversation. It is kept on the side chat as its `quote`, trimmed, and cut to
        MAX_SIDE_QUOTE_CHARS with SIDE_QUOTE_CUT after it; the model is given it with every question
        (_assistant_run). Whitespace alone is no selection. It is taken as it is given: nothing checks that the
        conversation has that text, which may have been repainted since, and nothing of the conversation is
        changed by it."""
        quote = selection.strip() if isinstance(selection, str) else ""
        if len(quote) > MAX_SIDE_QUOTE_CHARS:
            quote = quote[:MAX_SIDE_QUOTE_CHARS].rstrip() + "\n" + SIDE_QUOTE_CUT
        while True:
            parent = self._assistant_chat(project_id, item_id)
            with parent.lock:
                if parent.archived:      # put away between the two lines above: the chat has a new conversation now
                    continue
                closed, side = parent.side, Chat(parent.project_id, parent.item_id, parent=parent)
                side.quote = quote
                parent.side = side
            break
        if closed is not None:
            closed.stop = True
        return {"id": side.id, "parent": parent.id, "quote": side.quote, **side.since(0)}

    def _assistant_side(self, project_id: str, side_id: str, item_id: str = "") -> Chat:
        """The side chat with this id, if it is the one open on the chat's current conversation."""
        side = self._assistant_chat(project_id, item_id).side
        if side is None or side.id != side_id:
            raise ValueError(SIDE_CLOSED)
        return side

    def assistant_side_poll(self, project_id: str, side_id: str, since: int = 0, item_id: str = "") -> dict:
        return self._assistant_side(project_id, side_id, item_id).since(int(since or 0))

    def assistant_side_send(self, project_id: str, side_id: str, text: str, item_id: str = "") -> dict:
        """Ask in the side chat. The answer is given from the main conversation as it stands now, whether that
        is answering or not (_assistant_run), and only the side chat gets the question and the answer."""
        text = (text or "").strip()
        if not text:
            raise ValueError("Type a message first.")
        side = self._assistant_side(project_id, side_id, item_id)
        with side.lock:
            if side.running:
                raise RuntimeError(SIDE_WHILE_ANSWERING)
            side.add_user_text(text)
            side.running, side.stop = True, False
            side.emit("user", text=text)
        threading.Thread(target=self._assistant_run, args=(side,), daemon=True).start()
        return side.since(0)

    def assistant_side_stop(self, project_id: str, side_id: str, item_id: str = "") -> None:
        """Stop the side chat's answer. The main conversation's is not stopped by this."""
        self._assistant_side(project_id, side_id, item_id).stop = True

    def assistant_side_close(self, project_id: str, side_id: str, item_id: str = "") -> None:
        """End the side chat: its answer, if it is giving one, is stopped, and what was said in it is gone.
        The conversation it was opened from is left exactly as it is. Closing one that is already closed
        does nothing."""
        parent = self._assistant_chat(project_id, item_id)
        with parent.lock:
            if parent.side is not None and parent.side.id == side_id:
                self._assistant_side_end(parent)

    @staticmethod
    def _assistant_side_end(parent: Chat) -> None:
        """Close the side chat that is open on `parent`, if one is, and stop what it is answering."""
        with parent.lock:
            side, parent.side = parent.side, None
        if side is not None:
            side.stop = True

    @staticmethod
    def _assistant_side_context(parent: Chat) -> str:
        """The main conversation as a side chat's model is given it (SIDE_CONTEXT): what the person sees in
        it at this moment, as plain text. It is read from the conversation's events, not its `messages`, so
        that it has the part of an answer that has arrived so far while the parent is still answering; the
        events are copied with the parent's lock held and nothing of the parent is changed. A step's output
        is cut to MAX_SIDE_TOOL_CHARS, and the whole to its most recent MAX_TRANSCRIPT_CHARS."""
        seen = parent.since(0)
        lines = []
        for event in seen["events"]:
            kind, text = event.get("type"), str(event.get("text") or "").strip()
            if kind == "user":
                shots = len(event.get("images") or [])
                attached = f"[attached {shots} screenshot{'' if shots == 1 else 's'}]" if shots else ""
                lines.append("Person: " + "\n".join(part for part in (attached, text) if part))
            elif kind == "text":
                if text:
                    lines.append(f"Assistant: {text}")
            elif kind == "tool":
                state, ask = event.get("state"), event.get("ask") or {}
                what = " ".join(str(part) for part in (event.get("name"), event.get("summary")) if part)
                if state == "pending":
                    asked = " ".join(str(ask[key]) for key in ("title", "heading", "code") if ask.get(key))
                    lines.append(f"[The assistant wants to use {what}. It is waiting for the person's approval: {asked}]")
                    continue
                output = _clip(str(event.get("output") or "").strip(), MAX_SIDE_TOOL_CHARS)
                lines.append(f"[The assistant used {what}: {state}]" + (f"\n{output}" if output else ""))
            elif text:      # a note or an error the chat showed
                lines.append(f"[{text}]")
        state = "the assistant there is still working on its answer" if seen["running"] else "the assistant there is not answering now"
        transcript = _clip("\n\n".join(lines), MAX_TRANSCRIPT_CHARS, tail=True) or "(Nothing has been said in it yet.)"
        return SIDE_CONTEXT.format(state=state, transcript=transcript)

    # ---- history -----------------------------------------------------------
    # The conversations of a chat, for the History view: the archived ones, and first of all the current one,
    # marked as such. Listing, searching, renaming, deleting and clearing make no Chat and take neither
    # Chat.lock nor _assistant_lock, so they do not wait for a chat that is answering. They read and write
    # the history's files (desktop/chat_history.py); of the current conversation the first two only read a
    # summary (_assistant_current), and the other three act on archived conversations alone: the current
    # one's id is not in the history, so it is refused like any that is not. assistant_history_open is the
    # one that changes the current conversation, and assistant_forget_project, last, deletes all of a removed
    # project's conversations.

    @staticmethod
    def _assistant_conversation_id(conversation_id: str) -> str:
        """An archived conversation's id, or ValueError for anything that is not one."""
        if not isinstance(conversation_id, str) or not chat_history.CONVERSATION_ID.fullmatch(conversation_id):
            raise ValueError("Unknown conversation.")
        return conversation_id

    def _assistant_current(self, project_id: str, item_id: str = "", query: str | None = None) -> dict | None:
        """The chat's current conversation as the History view lists it: the summary an archived one has, of
        the conversation as it is now, plus "current": True. None while the person has said nothing in it:
        such a one is not kept either (_assistant_archive). With `query` it also has the `excerpt` a search
        gives, and is None when the query does not find it.

        Nothing is waited for: no lock is taken and no Chat is made. The Chat in memory is looked at as it
        is, with what an answer in progress has added so far (it only ever adds to `events`); when the chat
        has not been used since the app started, its file is read instead. A side chat is neither of these,
        so it is never listed."""
        key = f"{project_id}#{item_id}" if item_id else project_id
        chat = AssistantApi._assistant_chats.get(key)
        if chat is not None:
            if chat.archived:       # put away a moment ago: it is in the history, or it was empty
                return None
            record, written = {"id": chat.id, "title": chat.title, "created_at": chat.created_at,
                               "active_at": chat.active_at, "events": list(chat.events)}, time.time()
        else:
            path = _chat_file(project_id, item_id)
            try:
                record, written = json.loads(path.read_text()), path.stat().st_mtime
            except (OSError, ValueError):
                return None
            # A file from before conversations had an id is given one by the Chat made from it, not here.
            conversation_id = record.get("id") if isinstance(record, dict) else None
            if not isinstance(conversation_id, str) or not chat_history.CONVERSATION_ID.fullmatch(conversation_id):
                return None
        events = record.get("events")
        if not isinstance(events, list) or not any(isinstance(e, dict) and e.get("type") == "user" for e in events):
            return None
        current = {**chat_history.summary_of(record["id"], record, item_id, written), "current": True}
        if query is None:
            return current
        excerpt = chat_history.excerpt_of(record, query)
        return None if excerpt is None else {**current, "excerpt": excerpt}

    @staticmethod
    def _assistant_listed(current: dict | None, archived: list[dict]) -> list[dict]:
        """The rows of the History view: the current conversation first, whenever it was last active, then
        the archived ones. One that is already among those (it was put away while they were read) is listed
        once, as the history has it."""
        if current is None or any(summary["id"] == current["id"] for summary in archived):
            return archived
        return [current, *archived]

    def assistant_history(self, project_id: str, item_id: str = "") -> dict:
        """The conversations of the project's chat, or with `item_id` of that item's:
        [{"id", "title", "created_at", "active_at", "messages": how many, "item_id"}, ...]. The first is the
        current conversation, with "current": True, once the person has said something in it; after it come
        the archived ones, newest first by last activity."""
        project_id, item_id = self._assistant_ids(project_id, item_id)
        current = self._assistant_current(project_id, item_id)      # before the history: "New chat" moves it there
        return {"conversations": self._assistant_listed(current, self._assistant_history().list(project_id, item_id))}

    def assistant_history_search(self, project_id: str, query: str, item_id: str = "") -> dict:
        """Those of that list that have every word of `query` in their title or in what was said, each with an
        `excerpt` of where. An empty query is the whole list, each with the excerpt "". From the project's chat a
        query also finds the archived conversations of the project's work items, each with the `item_id` it
        belongs to ("" for the project's own): such a one is opened in that item's chat, never in the project's.
        From an item's chat only that item's are searched. The chat's own current conversation is matched the
        same way and stays first, with "current": True; the current conversation of a work item's chat is not
        looked at from the project's."""
        project_id, item_id = self._assistant_ids(project_id, item_id)
        current = self._assistant_current(project_id, item_id, query if isinstance(query, str) else "")
        items = not item_id and isinstance(query, str) and bool(query.split())
        return {"conversations": self._assistant_listed(current, self._assistant_history().search(project_id, query, item_id, items=items))}

    def assistant_history_rename(self, project_id: str, conversation_id: str, title: str, item_id: str = "") -> dict:
        """Give an archived conversation another title, and return its summary. Its `active_at` stays, so it keeps
        its place in the list, and its screenshots are left where they are."""
        project_id, item_id = self._assistant_ids(project_id, item_id)
        conversation_id = self._assistant_conversation_id(conversation_id)
        title = " ".join(title.split()) if isinstance(title, str) else ""
        if not 1 <= len(title) <= MAX_RENAMED:
            raise ValueError("Give the conversation a title.")
        history = self._assistant_history()
        try:
            record = history.load(project_id, item_id, conversation_id)
        except KeyError:
            raise ValueError(GONE_FROM_HISTORY) from None
        record["title"] = title
        history.save(project_id, item_id, record)
        summary = next((s for s in history.list(project_id, item_id) if s["id"] == conversation_id), None)
        if summary is None:         # deleted while it was renamed
            raise ValueError(GONE_FROM_HISTORY)
        return summary

    def assistant_history_delete(self, project_id: str, conversation_id: str, item_id: str = "") -> None:
        """Remove an archived conversation and its screenshots from this Mac."""
        project_id, item_id = self._assistant_ids(project_id, item_id)
        conversation_id = self._assistant_conversation_id(conversation_id)
        if not self._assistant_history().delete(project_id, item_id, conversation_id):
            raise ValueError(GONE_FROM_HISTORY)

    def assistant_history_clear(self, project_id: str, item_id: str = "") -> dict:
        """Remove every archived conversation of the project's chat, or with `item_id` of that item's, and say
        how many that was. The project's chat clears its own history only: an item's is cleared from that item's chat."""
        project_id, item_id = self._assistant_ids(project_id, item_id)
        history = self._assistant_history()
        deleted = sum(1 for summary in history.list(project_id, item_id) if history.delete(project_id, item_id, summary["id"]))
        return {"deleted": deleted}

    def assistant_history_open(self, project_id: str, conversation_id: str, item_id: str = "") -> dict:
        """Make an archived conversation of this chat the current one again, and return what assistant_open
        returns for it. The conversation that was current goes into the history first, as "New chat" puts it
        there (_assistant_archive). Unlike "New chat", this is refused while the chat is answering or waiting
        for an approval, and then nothing is changed.

        A conversation is in one place at a time: its record and screenshots move out of the history and into
        the current conversation's place, and go back under the same id when it is next archived. The Chat
        made from the file has its `messages`, so the next message continues it."""
        project_id, item_id = self._assistant_ids(project_id, item_id)
        conversation_id = self._assistant_conversation_id(conversation_id)
        chat = self._assistant_chat(project_id, item_id)
        with chat.lock:
            # An approval is only ever waited for inside an answer, so it is looked at first: it is the reason to give.
            if chat.waiting:
                raise RuntimeError(OPEN_WHILE_WAITING)
            if chat.running:
                raise RuntimeError(OPEN_WHILE_ANSWERING)
        history = self._assistant_history()
        try:
            history.load(project_id, item_id, conversation_id)      # is it there? Nothing is moved yet
        except KeyError:
            raise ValueError(GONE_FROM_HISTORY) from None
        key = f"{project_id}#{item_id}" if item_id else project_id
        while True:
            self._assistant_archive(chat)
            # The archiving let go of _assistant_lock, so a call since (the page's poll) may have started an
            # empty conversation for this chat. With the lock held and none there, the next Chat made is the
            # one that reads the file written here; one that is there is put away like the first.
            with AssistantApi._assistant_lock:
                started = AssistantApi._assistant_chats.get(key)
                if started is None:
                    try:
                        record = history.load(project_id, item_id, conversation_id, images_to=chat.images)
                    except KeyError:        # deleted since it was looked for
                        raise ValueError(GONE_FROM_HISTORY) from None
                    chat.path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = chat.path.with_suffix(".tmp")
                    tmp.write_text(json.dumps({**record, "id": conversation_id}))      # the id it is listed under
                    tmp.replace(chat.path)
                    history.delete(project_id, item_id, conversation_id)
                    break
            chat = started
        return self.assistant_open(project_id, item_id)

    def assistant_forget_project(self, project_id: str) -> dict:
        """Delete every conversation of a project from this Mac, and return {"deleted": n}, how many archived
        ones that was. It is for a project that has just been removed from the factory, which on its own
        leaves them all in place: the project is therefore not looked up, only its id is checked.

        What is running in the project's chats is stopped, as "New chat" stops it, and nothing is archived.
        Then the archived conversations go, with their screenshots, and so do the current ones (the project's
        and every item's) and the rest of the project's chat folder, the logs of background commands. Once
        the project is gone the app has no other place to delete them from. The checkout is left alone."""
        project_id, _ = self._assistant_ids(project_id)

        def chats() -> list[tuple[str, Chat]]:
            return [(key, chat) for key, chat in AssistantApi._assistant_chats.items() if chat.project_id == project_id]

        with AssistantApi._assistant_lock:
            open_now = [chat for _, chat in chats()]
        for chat in open_now:
            self.assistant_stop(project_id, chat.item_id)
            chat.stop_processes()
        deadline = time.time() + 5
        while any(chat.running for chat in open_now) and time.time() < deadline:
            time.sleep(0.05)
        history = self._assistant_history()
        # _assistant_lock is held until the files are gone, so no call in between makes a Chat from one of
        # them. A chat made since the first look (the page's poll) is dropped like the others, and a save()
        # of a run that outlived the wait above does nothing: its Chat is marked as no longer current.
        with AssistantApi._assistant_lock:
            for key, chat in chats():
                del AssistantApi._assistant_chats[key]
                chat.stop = True
                chat.stop_processes()
                with chat.lock:
                    chat.archived = True
                    self._assistant_side_end(chat)
            deleted = sum(1 for project, item_id in history.scopes(project_id)
                          for summary in history.list(project, item_id) if history.delete(project, item_id, summary["id"]))
            current = CHATS / f"{project_id}.json"
            current.unlink(missing_ok=True)
            current.with_suffix(".tmp").unlink(missing_ok=True)
            for folder in (current.with_suffix(".images"), CHATS / project_id):      # the second holds items/ and history/
                if folder.is_symlink():
                    folder.unlink()
                elif folder.is_dir():
                    shutil.rmtree(folder)
        return {"deleted": deleted}

    # ---- the loop ----------------------------------------------------------

    def _assistant_converse(self, model_id: str, system: str, messages: list[dict], on_text, should_stop,
                            on_tool=None, on_usage=None, tools: list[dict] | None = None) -> tuple[dict, str]:
        """One model turn, streamed. Returns the assistant message and the stop reason.
        `on_usage` is given the token counts Bedrock reports for the call. `tools` is what the model may
        call: TOOLS unless given (a side chat gives SIDE_TOOLS).

        The stream is read on its own thread: Bedrock can go quiet for a minute while the
        model composes a long tool call, and Stop has to work during that silence too.

        Prompt caching: one question is often many calls, each sending the tools, the system prompt and the
        whole conversation so far. Cache points mark where what an earlier call sent ends (after the tools,
        after the fixed part of the system prompt, and at the end of this call's conversation, for the next
        call to read), so Bedrock reads it from its cache instead of charging it in full. They are added to
        what is sent only, never to `messages`: Bedrock takes at most four in a request. A model that
        refuses them is asked again without, and not sent them again (`_assistant_uncached`)."""
        region = self._assistant_settings().get("region") or "us-west-2"
        client = boto3.client("bedrock-runtime", region_name=region, config=Config(read_timeout=300, retries={"max_attempts": 3}))
        state = {"content": [], "current": None, "reason": "end_turn", "error": None, "stream": None, "abandoned": False,
                 "started": False}
        done = threading.Event()

        offered = TOOLS if tools is None else tools

        def request(cache: bool) -> dict:
            conversation = messages
            if cache and messages:
                conversation = [*messages[:-1], {**messages[-1], "content": [*messages[-1]["content"], CACHE_POINT]}]
            return {"modelId": model_id, "system": _system_blocks(system, cache), "messages": conversation,
                    "toolConfig": {"tools": [*offered, CACHE_POINT] if cache else offered},
                    "inferenceConfig": {"maxTokens": MAX_OUTPUT_TOKENS}}

        def close() -> None:
            current, state["current"] = state["current"], None
            if current and "toolUse" in current:
                raw = current["toolUse"]["input"]
                try:
                    current["toolUse"]["input"] = json.loads(raw) if raw.strip() else {}
                except json.JSONDecodeError:      # cut off mid-call, usually by the output limit
                    current["toolUse"]["input"] = {"_truncated": True}
                state["content"].append(current)
            elif current and current["text"].strip():
                state["content"].append(current)

        def receive(cache: bool) -> None:
            response = client.converse_stream(**request(cache))
            state["stream"] = response["stream"]
            for event in response["stream"]:
                if state["abandoned"]:
                    response["stream"].close()
                    return
                if "contentBlockStart" in event or "contentBlockDelta" in event:
                    state["started"] = True
                # Only text and tool calls are kept. Anything else a model streams (its reasoning, as
                # `reasoningContent`, or a kind of block a later model adds) starts no block and adds to none,
                # so the text and the tool calls around it come out as they would without it. It is not sent
                # back either: the conversation holds what was said and done.
                if "contentBlockStart" in event:
                    close()
                    start = event["contentBlockStart"].get("start") or {}
                    if "toolUse" in start:
                        state["current"] = {"toolUse": {"toolUseId": start["toolUse"]["toolUseId"], "name": start["toolUse"]["name"], "input": ""}}
                        if on_tool:      # the call may take a while to arrive; show it straight away
                            on_tool(start["toolUse"]["toolUseId"], start["toolUse"]["name"])
                elif "contentBlockDelta" in event:
                    delta, current = event["contentBlockDelta"].get("delta") or {}, state["current"]
                    if "text" in delta:
                        if current is None or "text" not in current:
                            close()
                            current = state["current"] = {"text": ""}
                        piece = delta["text"] or ""
                        current["text"] += piece
                        if piece:      # some models open their answer with an empty piece: nothing to show yet
                            on_text(piece)
                    elif "toolUse" in delta and current and "toolUse" in current:
                        # The input is JSON text: whole in one piece, in fragments, or empty for a call without arguments.
                        current["toolUse"]["input"] += delta["toolUse"].get("input") or ""
                elif "contentBlockStop" in event:
                    close()
                elif "messageStop" in event:
                    state["reason"] = event["messageStop"].get("stopReason", "end_turn")
                elif "metadata" in event:
                    usage = event["metadata"].get("usage")
                    if usage and on_usage:
                        on_usage(usage)
            close()

        def read() -> None:
            cache = model_id not in AssistantApi._assistant_uncached
            try:
                try:
                    receive(cache)
                except ClientError as exc:
                    # Bedrock words a refused cache point differently from model to model, so the wording isn't
                    # read: a request it calls invalid is sent once more without them, before any of the answer
                    # has arrived. If that one is taken, the cache points were what was wrong with the first.
                    if not cache or state["started"] or state["abandoned"] or not _refused(exc):
                        raise
                    receive(False)
                    if not state["abandoned"]:
                        AssistantApi._assistant_uncached.add(model_id)
            except Exception as exc:  # noqa: BLE001 - handed to the caller below
                if not state["abandoned"]:
                    state["error"] = exc
            finally:
                done.set()

        threading.Thread(target=read, daemon=True).start()
        while not done.wait(0.1):
            if should_stop():
                # Don't close the stream from here: that waits for the reader's blocked read, which is
                # the very silence being escaped. The reader closes it when it next wakes up.
                state["abandoned"] = True
                # A half-streamed tool call can't be answered; keep only what was said.
                said = [dict(b) for b in state["content"] if "text" in b]
                current = state["current"]
                if current and "text" in current and current["text"].strip():
                    said.append({"text": current["text"]})
                return {"role": "assistant", "content": said}, "stopped"
        if state["error"]:
            raise state["error"]
        return {"role": "assistant", "content": state["content"]}, state["reason"]

    def _assistant_complete(self, model_id: str, system: str, messages: list[dict], tools: list[dict], tool_name: str,
                            max_tokens: int = 2000) -> dict:
        """One short, non-streamed model call that must answer with `tool_name`; returns that tool's input.
        Blocks of the answer that are not that tool call (text, a model's reasoning) are passed over."""
        region = self._assistant_settings().get("region") or "us-west-2"
        client = boto3.client("bedrock-runtime", region_name=region, config=Config(read_timeout=120, retries={"max_attempts": 3}))

        def ask(forced: bool) -> dict | None:
            choice = {"tool": {"name": tool_name}} if forced else {"auto": {}}
            told = system if forced else f"{system}\n\nAnswer only by calling the {tool_name} tool. Do not reply in text."
            response = client.converse(modelId=model_id, system=[{"text": told}], messages=messages,
                                       toolConfig={"tools": tools, "toolChoice": choice},
                                       inferenceConfig={"maxTokens": max_tokens})
            return next((block["toolUse"].get("input") or {} for block in response["output"]["message"]["content"]
                         if block.get("toolUse", {}).get("name") == tool_name), None)

        # Some models, of any provider (Claude Fable 5.2 among them), refuse a forced tool choice. They are
        # asked to call the tool instead, which they do. Each provider words that refusal its own way, so the
        # wording isn't read: a forced request Bedrock calls invalid is asked once more unforced. If that one
        # is taken, the forced choice was what was wrong with the first, and the model is remembered so the
        # refused call isn't repeated. If it is refused as well, its error is the one raised.
        unforced = 2
        if model_id not in AssistantApi._assistant_unforced:
            try:
                answer = ask(forced=True)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code", "").lower() != "validationexception":
                    raise
                answer = ask(forced=False)
                AssistantApi._assistant_unforced.add(model_id)
                unforced -= 1
            if answer is not None:
                return answer
        for _ in range(unforced):
            answer = ask(forced=False)
            if answer is not None:
                return answer
        raise RuntimeError("The model didn't return a draft.")

    def assistant_draft_issue(self, project_id: str, description: str) -> dict:
        """Turn a plain description into an issue draft (title, body, task or PRD) for the person to confirm."""
        description = (description or "").strip()
        if not description:
            raise ValueError("Describe what you want done first.")
        project = self._assistant_project(project_id)
        workspace = self._assistant_workspace(project_id)
        context, open_ids = self._assistant_filed(project_id)
        if (workspace / ".git").exists():
            try:
                context.append("Files in the repository:\n" + _clip(self._tool_list_files(None, project, workspace, {}, None), 4000))
                readme = next((f for f in workspace.iterdir() if f.name.lower().startswith("readme")), None)
                if readme:
                    context.append("README:\n" + readme.read_text(errors="replace")[:3000])
            except OSError:
                pass
        system = DRAFT_SYSTEM.format(project=project_id, repo=project.get("repo_url", ""), context="\n\n".join(context))
        try:
            draft = self._assistant_complete(self._assistant_model(), system,
                                             [{"role": "user", "content": [{"text": description}]}], [DRAFT_TOOL], "draft_issue")
        except (ClientError, BotoCoreError) as exc:
            raise RuntimeError(self._assistant_error(exc)) from None
        title = " ".join(str(draft.get("title", "")).split())[:120]
        if not title:
            raise RuntimeError("The model didn't return a draft.")
        # Only what the form can offer is kept: open issues of this project, on a tracker that can link them.
        wanted = draft.get("depends_on") or []
        named = (str(d).strip().lstrip("#").strip() for d in (wanted if isinstance(wanted, (list, tuple)) else []))
        depends_on = [d for d in dict.fromkeys(named) if d in open_ids] if self._assistant_can_depend(project) else []
        return {"title": title, "body": str(draft.get("body", "")).strip(), "kind": "prd" if draft.get("kind") == "prd" else "task",
                "depends_on": depends_on, "model_id": self._assistant_model()}

    @staticmethod
    def _assistant_can_depend(project: dict) -> bool:
        """Can the project's tracker record what an issue waits for? Read off the adapter's class, as the board does."""
        kind = (project.get("tracker") or {}).get("type", "github")
        return bool(getattr(trackers.TRACKERS.get(kind), "can_depend", False))

    def _assistant_filed(self, project_id: str) -> tuple[list[str], dict[str, str]]:
        """Context for a drafting call: the project's open issues with their ids, so that none is filed twice and
        a draft can name the ones it waits for. Open is an item on the board that is not finished or cancelled,
        or a backlog issue, where the backlog can be listed. Best effort: what cannot be read is left out.
        Returns the context (at most MAX_FILED issues are shown) and every open issue found, its title by its id."""
        found: dict[str, str] = {}
        try:
            for item in self.factory_board(project_id)["items"]:
                if item.get("status") not in (store.DONE, store.CANCELLED):
                    found.setdefault(str(item["item_id"]), item.get("title") or "")
        except Exception:  # noqa: BLE001 - context is a nicety
            pass
        try:
            for issue in self.factory_backlog(project_id).get("issues") or []:
                found.setdefault(str(issue["id"]), issue.get("title") or "")
        except Exception:  # noqa: BLE001 - no backlog to list here, or the tracker did not answer
            pass
        shown = [f"- {_ref(issue_id)} {' '.join(title.split())[:120] or '(untitled)'}" for issue_id, title in list(found.items())[:MAX_FILED]]
        return (["Open issues of this project, each with its id (do not duplicate them):\n" + "\n".join(shown)] if shown else []), found

    @staticmethod
    def _assistant_transcript(chat: Chat) -> str:
        """The conversation as plain text: what was said, and what was already handed to the agents."""
        lines = []
        for message in chat.messages:
            who = "Person" if message["role"] == "user" else "Assistant"
            for block in message["content"]:
                if block.get("text", "").strip():
                    lines.append(f"{who}: {block['text'].strip()}")
                elif "toolUse" in block:
                    name, args = block["toolUse"]["name"], block["toolUse"].get("input") or {}
                    if name == "create_issue":
                        lines.append(f"[The assistant asked to file an issue: {args.get('title', '')}]")
                    elif name == "tell_agent":
                        lines.append(f"[The assistant asked to send this to the agent on item {args.get('item_id') or chat.item_id}: "
                                     f"{str(args.get('instructions', ''))[:400]}]")
        return "\n\n".join(lines)

    def assistant_draft_issues(self, project_id: str, item_id: str = "") -> dict:
        """Read the chat and draft the issues it adds up to, for the person to check before any is filed.

        Each draft has a `key` of its own in the batch and what it waits for: `depends_on`, ids of the project's
        open issues, and `depends_on_drafts`, keys of other drafts of the batch. Both are empty on a tracker that
        cannot record dependencies. `open_issues` has the title of each open issue a draft waits for, by its id."""
        project = self._assistant_project(project_id)
        chat = self._assistant_chat(project_id, item_id)
        with chat.lock:
            if chat.running:
                raise RuntimeError("The assistant is still answering. Wait for it to finish, then try again.")
            transcript = self._assistant_transcript(chat)
        if "Person: " not in transcript:
            raise ValueError("There's no conversation to draw on yet. Talk through what you want first.")
        context, open_issues = self._assistant_filed(project_id)
        system = DRAFTS_SYSTEM.format(project=project_id, repo=project.get("repo_url", ""), limit=MAX_DRAFTS, context="\n\n".join(context))
        ask = "The conversation:\n\n" + _clip(transcript, MAX_TRANSCRIPT_CHARS, tail=True) + "\n\nDraft the issues."
        try:
            drafted = self._assistant_complete(self._assistant_model(), system, [{"role": "user", "content": [{"text": ask}]}],
                                               [DRAFTS_TOOL], "draft_issues", max_tokens=8000)
        except (ClientError, BotoCoreError) as exc:
            raise RuntimeError(self._assistant_error(exc)) from None
        issues, named = [], {}
        for draft in (drafted.get("issues") or [])[:MAX_DRAFTS]:
            draft = draft if isinstance(draft, dict) else {}
            title = " ".join(str(draft.get("title", "")).split())[:120]
            if title:
                key = _draft_key(draft.get("key"), named)
                named[key] = _named(draft.get("depends_on"))
                issues.append({"key": key, "title": title, "body": str(draft.get("body", "")).strip(),
                               "kind": "prd" if draft.get("kind") == "prd" else "task", "depends_on": [], "depends_on_drafts": []})
        # An entry of depends_on that is the key of a draft kept here means that draft. Any other is read as the id of
        # an open issue, as people and models write one, and discarded when the project has no open issue with that id.
        if self._assistant_can_depend(project):
            among = _batch_deps({key: [d for d in deps if d in named] for key, deps in named.items()})
            for issue in issues:
                ids = (d.lstrip("#").strip() for d in named[issue["key"]] if d not in named)
                issue["depends_on"] = [d for d in dict.fromkeys(ids) if d in open_issues]
                issue["depends_on_drafts"] = among[issue["key"]]
        waited_for = dict.fromkeys(d for issue in issues for d in issue["depends_on"])
        return {"issues": issues, "open_issues": {d: " ".join(open_issues[d].split())[:120] for d in waited_for},
                "model_id": self._assistant_model()}

    def assistant_file_issues(self, project_id: str, issues: list[dict], item_id: str = "", queue: bool = True) -> dict:
        """File the drafts the person kept, handing them to the agents (`queue`) or only adding them
        to the backlog, and note it in the chat so the assistant knows they exist.

        A draft may say what it waits for, as `assistant_draft_issues` returns it: `depends_on`, ids of open issues,
        and `depends_on_drafts`, the `key` of other drafts sent here. A draft is filed after the drafts it waits for
        and is linked in the tracker to the issues they became. A key that is no draft's here is dropped: the
        person did not keep that draft. A draft that waits for one that could not be filed is not filed either.

        Returns `filed` and `failed`, each entry with its draft's `key` and `title`. A filed one has what
        `factory_create_issue` reported: `item_id`, `url`, `queued`, `linked`, `unlinked` and `refused`. One whose
        link could not be set is filed and not handed to the agents. A failed one has the reason as `error`."""
        chat = self._assistant_chat(project_id, item_id)
        wanted: dict[str, dict] = {}
        for issue in issues or []:
            title = " ".join(str(issue.get("title", "")).split())
            if title and len(wanted) < MAX_DRAFTS:
                key = _draft_key(issue.get("key"), wanted)
                wanted[key] = {"title": title, "body": str(issue.get("body", "")).strip(), "prd": issue.get("kind") == "prd",
                               "open": list(dict.fromkeys(d.lstrip("#").strip() for d in _named(issue.get("depends_on")))),
                               "drafts": _named(issue.get("depends_on_drafts"))}
        if not wanted:
            raise ValueError("Choose at least one issue to file.")
        with chat.lock:
            if chat.running:
                raise RuntimeError("The assistant is still answering. Wait for it to finish, then try again.")
        among = _batch_deps({key: draft["drafts"] for key, draft in wanted.items()})
        filed, failed = [], []
        created: dict[str, str] = {}    # draft key -> the id of the issue it became
        missing: dict[str, str] = {}    # draft key -> the title of a draft that was not filed
        for task in planner.ordered([{"key": key, "depends_on": deps} for key, deps in among.items()]):
            key, draft = task["key"], wanted[task["key"]]
            title = draft["title"]
            lost = [f'"{missing[d]}"' for d in task["depends_on"] if d in missing]
            if lost:
                missing[key] = title
                failed.append({"key": key, "title": title,
                               "error": f"Not filed, because it waits for {' and '.join(lost)}, which could not be filed."[:300]})
                continue
            deps = list(dict.fromkeys([d for d in draft["open"] if d] + [created[d] for d in task["depends_on"]]))
            try:
                made = self.factory_create_issue(project_id, title, draft["body"], draft["prd"], bool(queue), depends_on=deps)
            except Exception as exc:  # noqa: BLE001 - the rest are still worth filing
                missing[key] = title
                failed.append({"key": key, "title": title, "error": str(exc)[:300]})
                continue
            created[key] = str(made.get("item_id"))
            filed.append({"key": key, "item_id": made.get("item_id"), "title": title, "url": made.get("url") or "",
                          "queued": bool(made.get("queued", queue)), "linked": list(made.get("linked") or []),
                          "unlinked": list(made.get("unlinked") or []), "refused": made.get("refused") or ""})
        if filed:
            def listed(group) -> str:
                return "; ".join(f"#{f['item_id']} {f['title']}" for f in group)

            def unlinked(f) -> str:
                return "; ".join(f"{_ref(str(u.get('id')))} ({u.get('reason') or 'the tracker gave no reason'})" for u in f["unlinked"])

            # Asked to be handed over and was not: a link could not be set, or the tracker refused the label once they were.
            held = [f for f in filed if queue and not f["queued"]]
            went = [f for f in filed if f not in held]
            why = "; ".join(
                f"#{f['item_id']} {f['title']}, because "
                + (f"it could not be linked in the tracker to wait for {unlinked(f)}" if f["unlinked"]
                   else f"the tracker refused the label that hands it over ({f['refused'] or 'it gave no reason'})") for f in held)
            unset = " ".join(f"#{f['item_id']} could not be linked in the tracker to wait for {unlinked(f)}."
                             for f in went if f["unlinked"])
            where = "handed to the agents" if queue else "added to the backlog"
            note = f"Filed from this conversation and {where}: {listed(went)}" if went else ""
            told = (f"I filed these issues from our conversation; they are "
                    f"{'with the agents now' if queue else 'in the backlog, not yet with the agents'}, so don't file them again: "
                    f"{listed(went)}") if went else ""
            if held:
                note += (f"{'. Filed but' if went else 'Filed from this conversation, but'} not handed to the agents: {why}. Each "
                         "can be handed over from the board's Backlog column, once what it waits for is linked in the tracker.")
                told += (f"{'. I filed these too' if went else 'I filed these issues from our conversation'}, but they were not handed "
                         f"to the agents and no agent is working on them, so don't file them again: {why}")
            if unset:
                note += f". {unset} Link the issues in the tracker before you hand it over, or it will not wait."
                told += f". {unset.rstrip('.')}"
            with chat.lock:
                chat.emit("note", text=note)
                chat.add_user_text(f"({told})")
            chat.save()
        return {"filed": filed, "failed": failed}

    def _assistant_run(self, chat: Chat) -> None:
        """Answer the newest message of `chat`, on a thread of its own. A side chat (`chat.parent`) is answered
        the same way with three differences: its instructions are SIDE_SYSTEM, they end with the main
        conversation as it stood when the question was asked, and after that the passage the side chat was
        opened about if there is one (SIDE_QUOTE), and the model is offered SIDE_TOOLS alone. The main
        conversation is read once, here, and nothing of it is written."""
        try:
            project = self._assistant_project(chat.project_id)
            workspace = self._assistant_workspace(chat.project_id)
            model_id = self._assistant_model()
            failed_rounds = 0
            side = chat.parent is not None
            context = "\n\n" + self._assistant_side_context(chat.parent) if side else ""
            if side and chat.quote:
                context += "\n\n" + SIDE_QUOTE.format(quote=chat.quote)
            # Given only for a side chat, so that the main chat's call is the one it has always been.
            offered = {"tools": SIDE_TOOLS} if side else {}
            for _ in range(MAX_STEPS):
                system = (SIDE_SYSTEM if side else SYSTEM) + "\n\n" + SYSTEM_NOW.format(
                    project=chat.project_id, repo=project.get("repo_url", ""), base=project.get("base_branch") or "main",
                    workspace=workspace, state=self._assistant_head(workspace) or "nothing checked out yet",
                    item=self._assistant_item_context(chat, project)).rstrip() + context
                chat.trim()
                live = {"event": None}

                def on_text(piece: str) -> None:
                    if live["event"] is None:
                        live["event"] = chat.emit("text", text=piece)
                    else:
                        chat.touch(live["event"], text=live["event"]["text"] + piece)

                preparing: dict[str, dict] = {}

                def on_tool(tool_id: str, name: str) -> None:
                    if not chat.stop:
                        preparing[tool_id] = chat.emit("tool", name=name, summary="", state="running", output="")

                message, reason = self._assistant_converse(model_id, system, chat.outgoing(), on_text, lambda: chat.stop, on_tool=on_tool,
                                                           on_usage=chat.count, **offered)
                if message["content"]:
                    chat.messages.append(message)
                calls = [b["toolUse"] for b in message["content"] if "toolUse" in b]
                if not calls or chat.stop:
                    for event in preparing.values():
                        chat.touch(event, state="stopped")
                    if reason == "max_tokens":
                        chat.emit("note", text="The answer was cut off at the length limit. Ask it to continue.")
                    break
                results = []
                for call in calls:
                    shown = preparing.pop(call["toolUseId"], None)
                    if chat.stop:
                        if shown:
                            chat.touch(shown, state="stopped")
                        results.append({"toolResult": {"toolUseId": call["toolUseId"], "status": "error",
                                                       "content": [{"text": "The person stopped the assistant before this ran."}]}})
                        continue
                    results.append(self._assistant_call(chat, project, workspace, call, shown))
                chat.messages.append({"role": "user", "content": results})
                if chat.stop:
                    break
                failed_rounds = failed_rounds + 1 if all(r["toolResult"].get("status") == "error" for r in results) else 0
                if failed_rounds >= MAX_FAILED_ROUNDS:
                    chat.emit("note", text="Stopped: the last few steps all failed the same way. Tell the assistant how to proceed, or try a different approach.")
                    break
            else:
                chat.emit("note", text=f"Stopped after {MAX_STEPS} steps. Say “continue” to keep going.")
            if chat.stop:
                chat.emit("note", text="Stopped.")
        except Exception as exc:  # noqa: BLE001 - whatever went wrong belongs in the chat, not a dead thread
            chat.emit("error", text=self._assistant_error(exc))
            # A request Bedrock calls invalid stays invalid: left in, the screenshots would fail every later message too.
            if (isinstance(exc, ClientError) and exc.response.get("Error", {}).get("Code") == "ValidationException"
                    and chat.forget_unanswered_images()):
                chat.emit("note", text="The screenshots in that message were left out of the conversation, in case they are what "
                                       "Bedrock refused (not every model takes images). Attach them again to retry.")
        finally:
            chat._repair()
            chat.save()
            chat.running = False
            chat.touch(chat.events[-1])    # wake the poller so it sees running=False

    def _assistant_item_context(self, chat: Chat, project: dict | None = None) -> str:
        """For a chat opened from a work item: what that item is, read fresh each turn. `project` is the
        project's record, for a caller that has read it already."""
        if not chat.item_id:
            return ""
        try:
            item = self.factory_item(chat.project_id, chat.item_id)
        except Exception:  # noqa: BLE001 - the chat still works without it
            return f"\nThis conversation is about work item {chat.item_id}.\n"
        into = ""
        if item.get("conflicted"):    # the branch its pull request is merged into: its own target, or the project's base branch
            into = target.of(project if project is not None else self._assistant_project(chat.project_id), item)
        facts = {"Item": item.get("item_id"), "Title": item.get("title"), "Kind": item.get("kind"),
                 "Status": store.item_state(item), "Branch": item.get("branch"),
                 "Pull request": f"#{item['pr_number']} {item.get('pr_url') or ''}".strip() if item.get("pr_number") else None,
                 "Issue": item.get("url"), "Error": item.get("error"),
                 "Awaiting approval": "the agent's changes are pushed to the branch above, but no pull request is open yet; "
                                      "the person opens it from the item's panel" if item.get("awaiting_approval") else None,
                 "Merge conflict": f"the pull request does not merge cleanly into {into}" if item.get("conflicted") else None}
        lines = [f"{k}: {v}" for k, v in facts.items() if v]
        return ("\nThis conversation is about one work item. \"It\", \"this issue\" and \"the pull request\" mean this item "
                "unless the person says otherwise; do not ask which one they mean.\n" + "\n".join(lines)
                + "\nDescription:\n" + _clip(item.get("body") or "(none)", 3000) + "\n")

    def _assistant_error(self, exc: Exception) -> str:
        if isinstance(exc, ClientError):
            code = exc.response.get("Error", {}).get("Code", "")
            message = exc.response.get("Error", {}).get("Message", "")
            model_id = self._assistant_model()
            if code in ("AccessDeniedException", "ResourceNotFoundException", "ValidationException") and ("model" in message.lower() or code != "ValidationException"):
                return (f"Bedrock wouldn't run the model `{model_id}` ({code}: {message}). Pick another model at the top of this chat, "
                        "or enable access to it in the Bedrock console.")
            if code == "ThrottlingException":
                return "Bedrock is throttling requests for this model right now. Wait a moment and send that again."
            return f"{code}: {message}"
        if isinstance(exc, BotoCoreError):
            return f"Couldn't reach AWS: {exc}"
        return str(exc) or type(exc).__name__

    def _assistant_project(self, project_id: str) -> dict:
        self._factory()     # a read: it doesn't wait for an action in the app (FactoryApi._factory_lock)
        return self._factory_project(project_id)

    @staticmethod
    def _assistant_head(workspace: Path) -> str:
        if not (workspace / ".git").exists():
            return ""
        try:
            out = subprocess.run(["git", "log", "-1", "--format=%D | %h %s"], cwd=workspace, capture_output=True, text=True,
                                 timeout=10, env={**os.environ, "PATH": tool_path()})
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return f"currently at {out.stdout.strip()[:200]}" if out.returncode == 0 else ""

    # ---- tools -------------------------------------------------------------

    def _assistant_call(self, chat: Chat, project: dict, workspace: Path, call: dict, event: dict | None = None) -> dict:
        name, args = call["name"], call.get("input") or {}
        summary = {"factory_item": args.get("item_id"), "read_file": args.get("path"), "list_files": args.get("path") or ".",
                   "search": args.get("pattern"), "run_command": args.get("command"), "open_url": args.get("url"),
                   "check_page": args.get("url"), "process_output": args.get("process_id"), "stop_process": args.get("process_id"), "create_issue": args.get("title"),
                   "tell_agent": args.get("item_id") or "", "close_issue": args.get("item_id") or "",
                   "checkout": (f"pull request #{args['pull_request']}" if args.get("pull_request") else args.get("branch") or "base branch")}.get(name, "")
        if event is None:
            event = chat.emit("tool", name=name, summary=str(summary or ""), state="running", output="")
        else:
            chat.touch(event, summary=str(summary or ""))
        try:
            if args.get("_truncated"):
                raise ValueError("Your tool call was cut off before it was complete, so nothing was done. It was too long for one "
                                 "call: say the same thing more briefly.")
            handler = getattr(self, f"_tool_{name}", None)
            if handler is None:
                raise ValueError(f"There is no tool named {name}.")
            if chat.parent is not None and name not in SIDE_TOOL_NAMES:      # one it saw used in the main conversation
                raise ValueError(f"{name} cannot be used in a side chat, which only reads. Tell the person to ask for it in the main chat.")
            output = _clip(str(handler(chat, project, workspace, args, event)))
            chat.touch(event, state="done", output=output)
            return {"toolResult": {"toolUseId": call["toolUseId"], "content": [{"text": output or "(no output)"}]}}
        except Exception as exc:  # noqa: BLE001 - the model should see the failure and adapt
            output = _clip(str(exc) or type(exc).__name__)
            chat.touch(event, state="declined" if isinstance(exc, PermissionError) else "failed", output=output)
            return {"toolResult": {"toolUseId": call["toolUseId"], "status": "error", "content": [{"text": output}]}}

    @staticmethod
    def _inside(workspace: Path, path: str) -> Path:
        if not (workspace / ".git").exists():
            raise FileNotFoundError("Nothing is checked out yet. Use the checkout tool first.")
        root = workspace.resolve()
        target = (root / (path or ".")).resolve()
        if target != root and root not in target.parents:
            raise ValueError("That path is outside the checkout.")
        return target

    def _tool_factory_items(self, chat, project, workspace, args, event) -> str:
        items = self.factory_board(chat.project_id)["items"]
        if not items:
            return "The project has no work items yet."
        rows = [f"{i['item_id']} | {store.item_state(i)} | {i.get('kind')} | {i.get('title')}"
                f"{' | branch ' + i['branch'] if i.get('branch') else ''}{' | PR #' + str(i['pr_number']) if i.get('pr_number') else ''}"
                for i in items]
        return "id | status | kind | title | branch | pull request\n" + "\n".join(rows)

    def _tool_factory_item(self, chat, project, workspace, args, event) -> str:
        item = self.factory_item(chat.project_id, str(args.get("item_id", "")))
        history = [f"- {e.get('kind')}: {e.get('message')}" for e in item.get("events", [])[-15:]]
        # `state` says where it stands in words; the raw phase is only true while an agent holds the item.
        fields = {k: store.item_state(item) if k == "state" else item.get(k)
                  for k in ("item_id", "title", "kind", "status", "state", "phase", "attempts", "branch", "pr_number", "pr_url", "url", "error")
                  if k != "phase" or item.get("status") in store.ACTIVE}
        return json.dumps({k: v for k, v in fields.items() if v}, indent=1) + "\n\nDescription:\n" + (item.get("body") or "(none)") \
            + "\n\nRecent history:\n" + ("\n".join(history) or "(none)")

    def _assistant_git(self, workspace: Path, *args: str, token: str = "", cwd: Path | None = None, timeout: int = 300,
                       check: bool = True, chat: "Chat | None" = None) -> str:
        """Run git. With `chat`, the command is abandoned as soon as the person presses Stop."""
        env = {**os.environ, "PATH": tool_path(), "GIT_TERMINAL_PROMPT": "0"}
        env.pop("GITHUB_TOKEN", None)
        if token:    # passed for this one command only; never written into the checkout's config
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                       GIT_CONFIG_VALUE_0=f"Authorization: Basic {basic}")
        proc = subprocess.Popen(["git", *args], cwd=cwd or workspace, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, text=True, start_new_session=True)
        deadline = time.time() + timeout
        while True:
            try:
                out, err = proc.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                stopped = chat is not None and chat.stop
                if stopped or time.time() > deadline:
                    _kill(proc)
                    proc.communicate()
                    raise RuntimeError(f"git {args[0]} was stopped by the person." if stopped else f"git {args[0]} timed out.") from None
        if proc.returncode and check:
            raise RuntimeError(f"git {args[0]} failed: {(err or out).strip()[-1500:]}")
        return out.strip()

    def _tool_checkout(self, chat, project, workspace, args, event) -> str:
        repo_url = project["repo_url"].rstrip("/")
        token = secrets.github_token(project)
        if not (workspace / ".git").exists():
            workspace.parent.mkdir(parents=True, exist_ok=True)
            self._assistant_git(workspace, "clone", "--quiet", f"{repo_url}.git", str(workspace), token=token, cwd=workspace.parent, chat=chat)
        if not self._assistant_git(workspace, "config", "--get", "user.email", check=False):
            # No git identity on this Mac: merges and commits would refuse to run. Set one for this checkout only.
            self._assistant_git(workspace, "config", "user.name", "AWS Software Factory")
            self._assistant_git(workspace, "config", "user.email", "assistant@startup-factory.local")
        number, branch = args.get("pull_request"), (args.get("branch") or "").strip()
        if number:
            local = f"pr-{int(number)}"
            self._assistant_git(workspace, "fetch", "--quiet", "origin", f"+pull/{int(number)}/head:refs/remotes/origin/{local}", token=token, chat=chat)
            self._assistant_git(workspace, "checkout", "--quiet", "-B", local, f"origin/{local}")
        else:
            branch = branch or project.get("base_branch") or "main"
            if not re.fullmatch(r"[\w./-]+", branch) or branch.startswith("-"):
                raise ValueError("That isn't a branch name.")
            self._assistant_git(workspace, "fetch", "--quiet", "origin", token=token, chat=chat)
            self._assistant_git(workspace, "checkout", "--quiet", "-B", branch, f"origin/{branch}")
        head = self._assistant_git(workspace, "log", "-3", "--format=%h %s (%an, %ar)")
        return f"Checked out in {workspace}.\nLatest commits:\n{head}\n\nTop level:\n{self._tool_list_files(chat, project, workspace, {}, event)}"

    def _tool_list_files(self, chat, project, workspace, args, event) -> str:
        root = self._inside(workspace, args.get("path") or ".")
        if not root.is_dir():
            raise NotADirectoryError(f"{args.get('path')} is not a directory.")
        lines: list[str] = []

        def walk(directory: Path, depth: int) -> None:
            for entry in sorted(directory.iterdir(), key=lambda e: (e.is_file(), e.name.lower())):
                if len(lines) >= 300:
                    return
                rel = entry.relative_to(workspace.resolve())
                if entry.is_dir():
                    lines.append(f"{rel}/")
                    if depth < 2 and entry.name not in SKIP_DIRS:
                        walk(entry, depth + 1)
                else:
                    lines.append(str(rel))
        walk(root, 1)
        return "\n".join(lines) or "(empty)"

    def _tool_read_file(self, chat, project, workspace, args, event) -> str:
        target = self._inside(workspace, args.get("path", ""))
        if not target.is_file():
            raise FileNotFoundError(f"There is no file at {args.get('path')}.")
        data = target.read_bytes()[:2_000_000]
        if b"\0" in data[:4000]:
            return f"{args.get('path')} is a binary file ({target.stat().st_size} bytes)."
        lines = data.decode("utf-8", errors="replace").splitlines()
        start = max(1, int(args.get("start_line") or 1))
        count = max(1, min(int(args.get("max_lines") or 300), 1000))
        chunk = lines[start - 1:start - 1 + count]
        text = "\n".join(f"{start + i:>5}  {line}" for i, line in enumerate(chunk))
        more = len(lines) - (start - 1 + len(chunk))
        return text + (f"\n[{more} more lines; read again with start_line={start + len(chunk)}]" if more > 0 else "")

    def _tool_search(self, chat, project, workspace, args, event) -> str:
        target = self._inside(workspace, args.get("path") or ".")
        done = subprocess.run(["git", "grep", "-n", "-I", "--untracked", "-E", "-e", str(args.get("pattern", "")), "--", str(target)],
                              cwd=workspace, capture_output=True, text=True, timeout=60, env={**os.environ, "PATH": tool_path()})
        if done.returncode > 1:
            raise RuntimeError(done.stderr.strip()[-500:])
        root = str(workspace.resolve()) + "/"
        lines = [line.replace(root, "", 1)[:300] for line in done.stdout.splitlines()]
        return "\n".join(lines[:120]) + (f"\n[{len(lines) - 120} more matches]" if len(lines) > 120 else "") if lines else "No matches."

    def _assistant_approval(self, chat: Chat, event: dict, ask: dict, always_ask: bool = False) -> str:
        """Wait for the person to confirm. `ask` is the card the chat shows: title, ok label,
        and any of heading / markdown / code / note. Commands can be approved for the whole chat.
        An `alt` label adds a second way to say yes; returns "alt" when that one was chosen, else "once"."""
        if chat.allow_all and not always_ask:
            return "once"
        waiting = {"done": threading.Event(), "decision": "deny"}
        chat.waiting[event["id"]] = waiting
        chat.touch(event, state="pending", ask={**ask, "always": not always_ask})
        try:
            while not waiting["done"].wait(0.25):
                if chat.stop:
                    break
        finally:
            chat.waiting.pop(event["id"], None)
        if chat.stop or waiting["decision"] == "deny":
            raise PermissionError("The person declined this.")
        chat.touch(event, state="running")
        return "alt" if waiting["decision"] == "alt" and ask.get("alt") else "once"

    def _tool_run_command(self, chat, project, workspace, args, event) -> str:
        command = str(args.get("command", "")).strip()
        if not command:
            raise ValueError("No command given.")
        self._inside(workspace, ".")
        home = str(Path.home())
        self._assistant_approval(chat, event, {"title": "Run this on your Mac?", "code": command, "ok": "Run", "no": "Don't run",
                                               "note": f"Runs in {str(workspace).replace(home, '~', 1)}"})
        env = {**os.environ, "PATH": tool_path()}
        env.pop("GITHUB_TOKEN", None)
        shell = _shell()
        if args.get("background"):
            process_id = f"p{len(chat.procs) + 1}"
            log_path = CHATS / chat.project_id / f"{chat.item_id or 'project'}-{process_id}.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "wb") as log:
                proc = subprocess.Popen([shell, "-lc", command], cwd=workspace, env=env, stdout=log, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, start_new_session=True)
            chat.procs[process_id] = {"proc": proc, "log": log_path, "command": command}
            for _ in range(40):   # about 4s: long enough to see it bind a port or fall over
                if chat.stop or proc.poll() is not None:
                    break
                time.sleep(0.1)
            return f"Started as {process_id} (pid {proc.pid}).\n{self._tool_process_output(chat, project, workspace, {'process_id': process_id}, event)}"
        timeout = max(5, min(int(args.get("timeout_seconds") or 180), 900))
        proc = subprocess.Popen([shell, "-lc", command], cwd=workspace, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True)
        chunks: list[bytes] = []
        reader = threading.Thread(target=lambda: chunks.extend(iter(lambda: proc.stdout.read(4096), b"")), daemon=True)
        reader.start()
        deadline = time.time() + timeout
        note = ""
        while proc.poll() is None:
            if chat.stop:
                _kill(proc)
                note = "\n[stopped by the person]"
                break
            if time.time() > deadline:
                _kill(proc)
                note = f"\n[timed out after {timeout}s and was stopped; use background=true for commands that keep running]"
                break
            time.sleep(0.1)
        reader.join(timeout=3)
        output = _clip(b"".join(chunks).decode("utf-8", errors="replace"), 8000, tail=True)
        return f"exit code {proc.returncode if not note else 'none'}\n{output}{note}"

    def _tool_process_output(self, chat, project, workspace, args, event) -> str:
        proc = chat.procs.get(str(args.get("process_id", "")))
        if not proc:
            raise KeyError("There is no background command with that id.")
        code = proc["proc"].poll()
        output = _clip(proc["log"].read_text(errors="replace"), 6000, tail=True) if proc["log"].exists() else ""
        state = "still running" if code is None else f"exited with code {code}"
        return f"`{proc['command']}` is {state}.\nOutput:\n{output or '(nothing yet)'}"

    def _tool_stop_process(self, chat, project, workspace, args, event) -> str:
        proc = chat.procs.get(str(args.get("process_id", "")))
        if not proc:
            raise KeyError("There is no background command with that id.")
        if proc["proc"].poll() is None:
            _kill(proc["proc"])
            return "Stopped."
        return "It had already exited."

    def _tool_check_page(self, chat, project, workspace, args, event) -> str:
        url, script = str(args.get("url", "")).strip(), str(args.get("script") or "").strip()
        if not browser.LOCAL_URL.match(url):
            raise ValueError("Only pages served from this Mac can be checked: a http://localhost or http://127.0.0.1 URL.")
        self._assistant_approval(chat, event, {
            "title": "Check this page in a hidden browser?", "heading": url, "code": script, "ok": "Check it", "no": "Don't",
            "note": "Loads the page in a separate, hidden browser" + (" and runs this script in it." if script else " and reports what it shows.")})
        return browser.check_page(url, script, args.get("wait_seconds", 1), args.get("timeout_seconds") or 30, should_stop=lambda: chat.stop,
                                  width=args.get("width") or 1400, height=args.get("height") or 1000)

    def _tool_project_settings(self, chat, project, workspace, args, event) -> str:
        secret = re.compile(r"token$|password|api_?key", re.I)   # `max_tokens` is a number, a `token` is a credential

        def plain(value, key=""):
            if isinstance(value, dict):
                return {k: plain(v, k) for k, v in value.items()}
            if isinstance(value, (list, tuple, set)):
                return [plain(v) for v in value]
            return "(hidden)" if value and secret.search(key) else value

        def show(data) -> str:
            return json.dumps(plain(data), indent=1, default=str, sort_keys=True)

        stored = self._assistant_project(chat.project_id)   # read again: `project` is from the start of the turn
        settings = store.get_settings()
        default_model = store.default_model()
        keys = ("base_branch", "trigger_label", "review", "approve_before_pr", "resolve_conflicts", "auto_merge", "auto_approve_plans", "cache_dependencies", "paused", *_LIMITS)
        defaults = {key: project_setting(stored, key) for key in keys if key not in stored}
        return ("Stored project record, exactly as it is in the factory's table:\n" + show(stored)
                + f"\n\nCreated: {stored.get('created_at') or 'unknown'}. Last saved: {stored.get('updated_at') or 'unknown'}. Saving the "
                  "Configuration tab rewrites the whole record and moves the last-saved time, so an old time means no save has arrived since."
                + "\n\nNot stored, so these defaults apply:\n" + show(defaults)
                + f"\n\nModel in effect: {stored.get('model_id') or default_model}" + ("" if stored.get("model_id") else " (the factory's default)")
                + "\n\nFactory-wide settings:\n" + show(settings))

    def _assistant_open_issues(self, project_id: str, ids: list[str]) -> dict[str, str]:
        """The titles of the project's open issues with these ids. Open is an item on the board that is not
        finished or cancelled, or an issue the tracker says is open: a backlog issue, which only the tracker
        knows. Raises ValueError that names each id that is not one, and why."""
        on_board = {str(i["item_id"]): i for i in self.factory_board(project_id)["items"]}
        titles, wrong = {}, []
        for issue_id in ids:
            ref, item = _ref(issue_id), on_board.get(issue_id) or {}
            if item and item.get("status") not in (store.DONE, store.CANCELLED):
                titles[issue_id] = item.get("title") or "(untitled)"
            elif item.get("status") == store.DONE:
                wrong.append(f"item {ref} is already done")
            else:    # not on the board, or taken back from the agents: the tracker knows whether it is an open issue
                try:
                    issue = self.factory_issue(project_id, issue_id)
                except KeyError:
                    wrong.append(f"there is no issue {ref} in this project")
                    continue
                except Exception as exc:  # noqa: BLE001 - nothing is known about it, so it is not shown as a dependency
                    wrong.append(f"issue {ref} could not be read from the tracker ({str(exc)[:200] or type(exc).__name__})")
                    continue
                if issue.get("pull_request"):
                    wrong.append(f"{ref} is a pull request, not an issue")
                elif not issue.get("open"):
                    wrong.append(f"issue {ref} is closed")
                else:
                    titles[issue_id] = issue.get("title") or "(untitled)"
        if wrong:
            raise ValueError("Nothing was filed and the person was not asked: depends_on takes the ids of this project's open "
                             f"issues, and {'; '.join(wrong)}. factory_items lists the items on the board. Call create_issue "
                             "again with ids of open issues, or without depends_on if the issue waits for nothing.")
        return titles

    def _tool_create_issue(self, chat, project, workspace, args, event) -> str:
        title, body = " ".join(str(args.get("title", "")).split()), str(args.get("body", "")).strip()
        if not title:
            raise ValueError("The issue needs a title.")
        prd = args.get("kind") == "prd"
        wanted = args.get("depends_on") or []
        if not isinstance(wanted, (list, tuple)):
            raise ValueError('depends_on is a list of issue ids, for example ["12"]. Nothing was filed.')
        deps = list(dict.fromkeys(d for d in (str(d).strip().lstrip("#").strip() for d in wanted) if d))
        branch = args.get("target_branch")
        branch = branch.strip() if isinstance(branch, str) else branch
        # Checked before the person is asked, like the dependencies: the card never names a branch the issue can't target.
        if branch and not target.valid(branch):
            raise ValueError(f"Nothing was filed and the person was not asked: target_branch {str(branch)[:100]!r} is not a valid git "
                             "branch name. Call create_issue again with the name of the branch the person asked for, or "
                             "without target_branch if the work should go into the project's base branch.")
        # Checked before the person is asked, so the card never shows a dependency that will not be set.
        titles = self._assistant_open_issues(chat.project_id, deps) if deps else {}
        # The dependencies come before the body: the card cuts its markdown, and they must stay in view.
        waits_for = "".join(f"- {_ref(d)} {' '.join(titles[d].split())[:120]}\n" for d in deps)
        markdown = f"**Waits for**\n\n{waits_for}\n{body}" if deps else body
        if branch:    # ahead of the body for the same reason
            markdown = f"**Target branch** {branch}\n\n{markdown}"
        starts = "starts once the issues it waits for are done" if deps else "starts right away"
        # Filing work spends money, so "run everything in this chat" doesn't cover it. The person also
        # chooses here whether agents start on it now or it only joins the backlog.
        how = self._assistant_approval(chat, event, {
            "title": f"File this {'PRD' if prd else 'issue'}?", "heading": title, "markdown": markdown[:4000],
            "ok": "File and hand to agents", "alt": "File to backlog only", "no": "Don't file",
            "note": f"Handed to agents, work on it {starts}. In the backlog it waits until you hand it over from the board."},
            always_ask=True)
        queue = how != "alt"
        # Named only when there is one, so an issue for the base branch is filed with the call it always was.
        where = {"target_branch": branch} if branch else {}
        made = self.factory_create_issue(chat.project_id, title, body, prd, queue, depends_on=deps, **where)
        link = f" {made['url']}" if made.get("url") else ""
        into = f" It targets the branch {branch}: the work goes into {branch} instead of the project's base branch." if branch else ""
        linked = ", ".join(_ref(str(d)) for d in made.get("linked") or [])
        missing = "; ".join(f"{_ref(str(u.get('id')))} ({u.get('reason') or 'the tracker gave no reason'})" for u in made.get("unlinked") or [])
        waits = f" It is linked in the tracker to wait for {linked}." if linked else ""
        if missing and queue:
            return (f"Filed issue {made['item_id']}, but it was not handed to the agents, because it could not be linked in the "
                    f"tracker to wait for {missing}.{link}{into}{waits} No agent is working on it. Tell the person which link "
                    "is missing and why. They can link the issues in the tracker and then hand this one over from the board's "
                    "Backlog column.")
        if missing:
            return (f"Filed issue {made['item_id']} in the backlog only, as the person chose, so it was not handed to the agents. "
                    f"It could not be linked in the tracker to wait for {missing}.{link}{into}{waits} Tell the person which link is missing "
                    "and why. They should link the issues in the tracker before they hand this one over from the "
                    "board's Backlog column, or it will not wait.")
        if queue and made.get("refused"):
            return (f"Filed issue {made['item_id']} and linked it in the tracker to wait for {linked}, but it was not handed to the "
                    f"agents: the tracker refused the label that hands it over ({made['refused']}).{link}{into} No agent is working on "
                    "it. The person can try to hand it over from the board's Backlog column.")
        if queue:
            return (f"Filed issue {made['item_id']} and queued it for the agents.{link}{into}"
                    + (f"{waits} An agent starts it once everything it waits for is done." if linked else ""))
        return (f"Filed issue {made['item_id']} in the backlog only, as the person chose.{link}{into} No agent is working on it; "
                "they can hand it over from the board's Backlog column when they want it done." + waits)

    def _tool_tell_agent(self, chat, project, workspace, args, event) -> str:
        item_id = str(args.get("item_id") or chat.item_id or "")
        text = str(args.get("instructions") or args.get("feedback") or "").strip()
        if not item_id:
            raise ValueError("Say which item (item_id), or use create_issue for new work.")
        if not text:
            raise ValueError("Say what the agent should do.")
        status = (self.factory_item(chat.project_id, item_id) or {}).get("status")
        live = status in ("READY", "CLAIMED", "RUNNING")
        chat.touch(event, summary=f"item {item_id}")
        # Agent work spends money, so "run everything in this chat" doesn't cover it.
        self._assistant_approval(chat, event, {
            "title": (f"Send this note to the agent working on item {item_id}?" if live
                      else f"Send item {item_id} back to an agent with these instructions?"),
            "markdown": text[:4000], "ok": "Send to the agent", "no": "Don't send",
            "note": None if live else "An agent reworks the branch in a cloud sandbox, re-runs the checks and updates the pull request."},
            always_ask=True)
        how = self.factory_tell_agent(chat.project_id, item_id, text)["how"]
        return (f"The note is on its way to the agent working on item {item_id}; it picks it up within a step or two."
                if how == "note" else
                f"Item {item_id} is queued for an agent to rework. It moves to Working on the board, and the pull request "
                "is updated when the checks pass.")

    def _tool_close_issue(self, chat, project, workspace, args, event) -> str:
        item_id = str(args.get("item_id") or chat.item_id or "").strip()
        if not item_id:
            raise ValueError("Say which item to close (item_id). factory_items lists the project's items.")
        ref = f"#{item_id}" if item_id.isdigit() else item_id
        chat.touch(event, summary=f"item {item_id}")
        try:
            item = self.factory_item(chat.project_id, item_id) or {}
        except KeyError:    # never handed to the agents: a backlog issue, which only the tracker knows
            try:
                issue = self.factory_issue(chat.project_id, item_id)
            except KeyError:
                raise ValueError(f"There is no item or issue {ref} in this project. factory_items lists the project's items.") from None
            if issue.get("pull_request"):
                # GitHub numbers pull requests with its issues and hands one over as an issue. Closing it here would close
                # the pull request and leave its issue open and its item on the board: the id was misread. Say whose it
                # is (by address: a tracker in another repository has its own numbers), so the model can ask again.
                owner = next((i for i in self.factory_board(chat.project_id)["items"] if i.get("pr_url") and i["pr_url"] == issue.get("url")), None)
                whose = (f"It is the pull request of item #{owner['item_id']} ({owner.get('title') or '(untitled)'}): to drop that item, "
                         f"call close_issue with item_id {owner['item_id']}." if owner else
                         "close_issue closes issues; the person can close a pull request on GitHub.")
                raise ValueError(f"{ref} is a pull request, not an issue, so nothing was closed. {whose}")
            if not issue.get("open"):
                raise RuntimeError(f"Issue {ref} is already closed in the tracker. Nothing was closed.")
            item = {"title": issue.get("title")}
        if item.get("status") in store.ACTIVE:    # factory_close_issue refuses this too; no point asking the person first
            raise RuntimeError(f"An agent is working on item {ref} right now, so nothing was closed. The person can pause the "
                               "project or stop the agent, then close it once it stops.")
        if item.get("status") == store.DONE:
            raise RuntimeError(f"Item {ref} is already done and off the board. Nothing was closed.")
        title, pr = item.get("title") or "(untitled)", item.get("pr_number")
        want_pr = str(args.get("close_pr", True)).strip().lower() not in ("false", "0", "no")
        # Closing is the person's call every time, so "run everything in this chat" doesn't cover it. The card
        # names the issue and its pull request, so a misread id is caught here.
        ask = {"title": f"Close issue {ref}?", "heading": f"{ref} {title}", "ok": "Close issue", "no": "Keep it",
               "note": "It is closed in the tracker as not planned and leaves the board. It has no pull request. You can reopen it in the tracker."}
        if pr:
            both, only = f"Close issue and pull request #{pr}", "Close issue only"
            ask.update(ok=both if want_pr else only, alt=only if want_pr else both,
                       note=f"The issue is closed in the tracker as not planned and leaves the board. Pull request #{pr} belongs to it: "
                            "choose whether that is closed too (its branch is kept) or stays open. Both can be reopened.")
        try:
            how = self._assistant_approval(chat, event, ask, always_ask=True)
        except PermissionError:
            raise PermissionError(f"The person declined, so nothing was closed: issue {ref}{' and its pull request are' if pr else ' is'} "
                                  "as before.") from None
        close_pr = bool(pr) and (how == "alt") != want_pr    # the button the person pressed decides, not the argument
        done = self.factory_close_issue(chat.project_id, item_id, close_pr)
        said = f"Closed issue {ref} ({title}) in the tracker as not planned. It has left the board."
        if done.get("pr_closed"):
            return said + (f" Pull request #{pr} was closed too; its branch is kept. Both can be reopened: the issue in the tracker, "
                           "the pull request on GitHub.")
        if done.get("pr_error"):
            return said + (f" Pull request #{pr} could not be closed and is still open ({done['pr_error']}). The person can close it "
                           "on GitHub. The issue can be reopened in the tracker.")
        if pr:
            return said + (f" Pull request #{pr} was not closed{'' if close_pr else ', as the person chose'}: it is still open. "
                           "The issue can be reopened in the tracker.")
        return said + " It had no pull request. It can be reopened in the tracker."

    def _tool_open_url(self, chat, project, workspace, args, event) -> str:
        url = str(args.get("url", "")).strip()
        if not OPENABLE.match(url):
            raise ValueError("Only http://localhost URLs and https://github.com pages can be opened.")
        webbrowser.open(url)
        return f"Opened {url} in the browser."


@atexit.register
def _stop_everything() -> None:
    for chat in AssistantApi._assistant_chats.values():
        chat.stop_processes()
