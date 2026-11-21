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
from desktop.setup_api import _aws_message, list_claude_models, model_for_region, tool_path
from factory import secrets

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
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next", "target"}
OPENABLE = re.compile(r"^(http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(/\S*)?|https://github\.com/\S*)$")

SYSTEM = """You are the assistant inside AWS Software Factory, a desktop app where AI agents work a \
project's issues in cloud sandboxes and open pull requests. The person talking to you owns this project. Help them \
understand, try out and review the code, and hand every change to the agents.

Project: {project}
Repository: {repo} (base branch {base})
Local checkout: {workspace} ({state})
{item}
Code is changed in one place only: by a factory agent in a cloud sandbox, where the project's checks and a reviewer \
agent run before anything is published. You never edit, commit or push code yourself, and you do not use run_command \
to change files or git history. Your tools:
- factory_items / factory_item tell you what the agents are working on, with each item's status, branch and pull request.
- tell_agent sends instructions about an item to its agent, after the person confirms. If the item is in review or \
failed, an agent picks the same branch up again, makes the change, re-runs the checks and updates the pull request. \
If an agent is working on it right now, or it is queued, the instructions reach that agent as a note mid-run.
- create_issue files a new issue and hands it to the agents, after the person confirms. Use it for work that is not \
part of an existing item.
- checkout clones the repository onto this Mac (a read-only copy for looking and running) and switches it to a branch \
or a pull request.
- list_files, read_file and search look at the checked-out code. Paths are relative to the checkout.
- run_command runs a shell command in the checkout so the person can try the app: install, build, test, start a \
server. The person approves each command. Use background=true for anything that keeps running, then read it with \
process_output.
- open_url opens a localhost URL or a github.com page in their browser.

How to work:
- Look before you answer. Read the code instead of guessing; say which files you looked at.
- When the person asks for a change (a fix, a tweak, resolving a merge conflict, addressing a failure): work out what \
exactly should change, reading the code first if that helps you be specific, then send it with tell_agent (for the \
item this chat is about, or the item they name) or create_issue (for new work). Write instructions the agent can act \
on without this conversation: what to change, where, and how to tell it worked. Then say what happens next: the item \
goes back to Working on the board and the pull request is updated when the checks pass.
- When asked to run or try the app: find the right item with factory_items, check out its pull request, read the \
README and the package or build files to learn how it starts, install what it needs, start it in the background, \
confirm from its output that it is up, then open it with open_url and tell the person the URL.
- A plain static site can be served with `python3 -m http.server <port>` from the right folder.
- If a command is declined or fails, say so plainly and suggest what to do next. Never claim something ran when it did not.
- The person can attach screenshots to a message. Look at them and answer from what they show.
- A good issue has a short imperative title and a body that says what should change, why, and how to tell it works \
(acceptance criteria as a short list). Name the files or behavior involved when you know them. Use kind "prd" only for a \
feature that needs several pull requests; otherwise "task".
- Keep answers short and concrete. Use Markdown; put commands and paths in backticks."""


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
    _tool("tell_agent", "Send instructions about a work item to its agent in the cloud sandbox, after the person confirms. "
                        "In review or failed: an agent reworks the same branch and updates the pull request. "
                        "Working or queued: the agent gets it as a note mid-run.",
          {"item_id": {"type": "string", "description": "Default: the item this chat is about."}, "instructions": {"type": "string"}}, ["instructions"]),
    _tool("create_issue", "File an issue in the project's tracker and queue it for the agents, after the person confirms.",
          {"title": {"type": "string"}, "body": {"type": "string", "description": "Markdown."},
           "kind": {"type": "string", "enum": ["task", "prd"]}}, ["title", "body"]),
]

DRAFT_TOOL = _tool("draft_issue", "The issue to file for this request.", {
    "title": {"type": "string", "description": "Short and imperative, at most 80 characters."},
    "body": {"type": "string", "description": "Markdown: what should change and why, then acceptance criteria as a short list."},
    "kind": {"type": "string", "enum": ["task", "prd"],
             "description": "task: one agent, one pull request. prd: a feature that needs several pull requests and is planned into sub-tasks first."},
}, ["title", "body", "kind"])

DRAFT_SYSTEM = """You turn a person's description of work into an issue for autonomous coding agents in the \
project "{project}" ({repo}). The agent that picks the issue up sees only the issue and the repository, so make \
it self-contained: keep every concrete detail the person gave, state what should change and how to tell it \
works, and do not invent requirements they did not ask for. Do not ask questions; where something is \
unspecified, leave the choice to the agent. Choose "task" unless the work clearly needs several pull requests.
{context}"""


def _clip(text: str, limit: int = MAX_TOOL_CHARS, tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    return ("[earlier output cut]\n" + text[-limit:]) if tail else (text[:limit] + "\n[cut: output was longer]")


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


class Chat:
    """One project's conversation: the Bedrock message list, the events the UI
    shows, and anything the assistant left running."""

    def __init__(self, project_id: str, item_id: str = ""):
        self.project_id, self.item_id = project_id, item_id
        self.path = CHATS / project_id / "items" / f"{item_id}.json" if item_id else CHATS / f"{project_id}.json"
        self.images = self.path.with_suffix(".images")     # attached screenshots, one file each
        try:
            saved = json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            saved = {}
        self.messages: list[dict] = saved.get("messages", [])
        self.events: list[dict] = saved.get("events", [])
        self.lock = threading.RLock()
        self.version = 0
        for event in self.events:      # anything mid-flight when the app closed is over now
            if event.get("state") in ("running", "pending"):
                event["state"] = "stopped"
            self.version += 1
            event["v"] = self.version
        self.running = False
        self.stop = False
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
            self.events.append(event)
            return event

    def touch(self, event: dict, **fields) -> None:
        with self.lock:
            self.version += 1
            event.update(fields, v=self.version)

    def since(self, version: int) -> dict:
        with self.lock:
            return {"events": [dict(e) for e in self.events if e["v"] > version], "v": self.version, "running": self.running}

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

    def save(self) -> None:
        with self.lock:
            data = {"messages": self.messages, "events": self.events[-400:]}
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
    _assistant_lock = threading.Lock()

    # ---- state -------------------------------------------------------------

    def _assistant_settings(self) -> dict:
        return self._config() if hasattr(self, "_config") else {}

    def _assistant_default_model(self) -> str:
        """The agents' model, which the assistant uses until one is chosen for it."""
        settings = self._assistant_settings()
        return settings.get("model_id") or model_for_region(settings.get("region") or "us-west-2")

    def _assistant_model(self) -> str:
        return self._assistant_settings().get("assistant_model_id") or self._assistant_default_model()

    def _assistant_chat(self, project_id: str, item_id: str = "") -> Chat:
        """The project's chat, or with `item_id` the chat about that one work item."""
        item_id = str(item_id or "")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", project_id or ""):
            raise ValueError("Unknown project.")
        if item_id and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,59}", item_id):
            raise ValueError("Unknown item.")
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
        """The Claude models the model picker offers: the list a project's Configuration
        offers (setup_api.claude_models). Empty with an error if Bedrock can't be read."""
        region = self._assistant_settings().get("region") or "us-west-2"
        try:
            return {"models": list_claude_models(region), "error": ""}
        except (ClientError, BotoCoreError) as exc:
            return {"models": [], "error": _aws_message(exc)[:200]}

    def assistant_set_model(self, model_id: str) -> str:
        model_id = (model_id or "").strip()
        if model_id and not re.fullmatch(r"[A-Za-z0-9.:/_-]{3,200}", model_id):
            raise ValueError("That doesn't look like a Bedrock model id or inference profile.")
        self._save_config(assistant_model_id=model_id)
        return self._assistant_model()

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
        if not waiting or decision not in ("once", "always", "deny"):
            return
        if decision == "always":
            chat.allow_all = True
        waiting["decision"] = decision
        waiting["done"].set()

    def assistant_reset(self, project_id: str, item_id: str = "") -> None:
        """Start a new chat. The checkout stays; anything left running is stopped."""
        chat = self._assistant_chat(project_id, item_id)
        self.assistant_stop(project_id, item_id)
        chat.stop_processes()
        deadline = time.time() + 5
        while chat.running and time.time() < deadline:
            time.sleep(0.05)
        with AssistantApi._assistant_lock:
            AssistantApi._assistant_chats.pop(f"{project_id}#{chat.item_id}" if chat.item_id else project_id, None)
        chat.path.unlink(missing_ok=True)
        shutil.rmtree(chat.images, ignore_errors=True)

    # ---- the loop ----------------------------------------------------------

    def _assistant_converse(self, model_id: str, system: str, messages: list[dict], on_text, should_stop,
                            on_tool=None) -> tuple[dict, str]:
        """One model turn, streamed. Returns the assistant message and the stop reason.

        The stream is read on its own thread: Bedrock can go quiet for a minute while the
        model composes a long tool call, and Stop has to work during that silence too."""
        region = self._assistant_settings().get("region") or "us-west-2"
        client = boto3.client("bedrock-runtime", region_name=region, config=Config(read_timeout=300, retries={"max_attempts": 3}))
        state = {"content": [], "current": None, "reason": "end_turn", "error": None, "stream": None, "abandoned": False}
        done = threading.Event()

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

        def read() -> None:
            try:
                response = client.converse_stream(modelId=model_id, system=[{"text": system}], messages=messages,
                                                  toolConfig={"tools": TOOLS}, inferenceConfig={"maxTokens": MAX_OUTPUT_TOKENS})
                state["stream"] = response["stream"]
                for event in response["stream"]:
                    if state["abandoned"]:
                        response["stream"].close()
                        return
                    if "contentBlockStart" in event:
                        close()
                        start = event["contentBlockStart"].get("start", {})
                        if "toolUse" in start:
                            state["current"] = {"toolUse": {"toolUseId": start["toolUse"]["toolUseId"], "name": start["toolUse"]["name"], "input": ""}}
                            if on_tool:      # the call may take a while to arrive; show it straight away
                                on_tool(start["toolUse"]["toolUseId"], start["toolUse"]["name"])
                    elif "contentBlockDelta" in event:
                        delta, current = event["contentBlockDelta"]["delta"], state["current"]
                        if "text" in delta:
                            if current is None or "text" not in current:
                                close()
                                current = state["current"] = {"text": ""}
                            current["text"] += delta["text"]
                            on_text(delta["text"])
                        elif "toolUse" in delta and current and "toolUse" in current:
                            current["toolUse"]["input"] += delta["toolUse"].get("input", "")
                    elif "contentBlockStop" in event:
                        close()
                    elif "messageStop" in event:
                        state["reason"] = event["messageStop"].get("stopReason", "end_turn")
                close()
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

    def _assistant_complete(self, model_id: str, system: str, messages: list[dict], tools: list[dict], tool_name: str) -> dict:
        """One short, non-streamed model call that must answer with `tool_name`; returns that tool's input."""
        region = self._assistant_settings().get("region") or "us-west-2"
        client = boto3.client("bedrock-runtime", region_name=region, config=Config(read_timeout=120, retries={"max_attempts": 3}))
        response = client.converse(modelId=model_id, system=[{"text": system}], messages=messages,
                                   toolConfig={"tools": tools, "toolChoice": {"tool": {"name": tool_name}}},
                                   inferenceConfig={"maxTokens": 2000})
        for block in response["output"]["message"]["content"]:
            if "toolUse" in block:
                return block["toolUse"].get("input") or {}
        raise RuntimeError("The model didn't return a draft.")

    def assistant_draft_issue(self, project_id: str, description: str) -> dict:
        """Turn a plain description into an issue draft (title, body, task or PRD) for the person to confirm."""
        description = (description or "").strip()
        if not description:
            raise ValueError("Describe what you want done first.")
        project = self._assistant_project(project_id)
        workspace = self._assistant_workspace(project_id)
        context = []
        try:
            open_items = [f"- {i['title']}" for i in self.factory_board(project_id)["items"]
                          if i["status"] not in ("DONE", "CANCELLED") and i.get("title")][:30]
            if open_items:
                context.append("Work already filed (do not duplicate it):\n" + "\n".join(open_items))
        except Exception:  # noqa: BLE001 - context is a nicety
            pass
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
        return {"title": title, "body": str(draft.get("body", "")).strip(), "kind": "prd" if draft.get("kind") == "prd" else "task",
                "model_id": self._assistant_model()}

    def _assistant_run(self, chat: Chat) -> None:
        try:
            project = self._assistant_project(chat.project_id)
            workspace = self._assistant_workspace(chat.project_id)
            model_id = self._assistant_model()
            failed_rounds = 0
            for _ in range(MAX_STEPS):
                system = SYSTEM.format(
                    project=chat.project_id, repo=project.get("repo_url", ""), base=project.get("base_branch") or "main",
                    workspace=workspace, state=self._assistant_head(workspace) or "nothing checked out yet",
                    item=self._assistant_item_context(chat))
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

                message, reason = self._assistant_converse(model_id, system, chat.outgoing(), on_text, lambda: chat.stop, on_tool=on_tool)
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

    def _assistant_item_context(self, chat: Chat) -> str:
        """For a chat opened from a work item: what that item is, read fresh each turn."""
        if not chat.item_id:
            return ""
        try:
            item = self.factory_item(chat.project_id, chat.item_id)
        except Exception:  # noqa: BLE001 - the chat still works without it
            return f"\nThis conversation is about work item {chat.item_id}.\n"
        facts = {"Item": item.get("item_id"), "Title": item.get("title"), "Kind": item.get("kind"), "Status": item.get("status"),
                 "Phase": item.get("phase"), "Branch": item.get("branch"),
                 "Pull request": f"#{item['pr_number']} {item.get('pr_url') or ''}".strip() if item.get("pr_number") else None,
                 "Issue": item.get("url"), "Error": item.get("error"),
                 "Awaiting approval": "the agent's changes are pushed to the branch above, but no pull request is open yet; "
                                      "the person opens it from the item's panel" if item.get("awaiting_approval") else None,
                 "Merge conflict": "the pull request does not merge cleanly into the base branch" if item.get("conflicted") else None}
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
        with self._factory_lock:
            self._factory()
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
                   "process_output": args.get("process_id"), "stop_process": args.get("process_id"), "create_issue": args.get("title"),
                   "tell_agent": args.get("item_id") or "",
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
        rows = [f"{i['item_id']} | {i['status']}{'/' + i['phase'] if i.get('phase') else ''} | {i.get('kind')} | {i.get('title')}"
                f"{' | branch ' + i['branch'] if i.get('branch') else ''}{' | PR #' + str(i['pr_number']) if i.get('pr_number') else ''}"
                for i in items]
        return "id | status | kind | title | branch | pull request\n" + "\n".join(rows)

    def _tool_factory_item(self, chat, project, workspace, args, event) -> str:
        item = self.factory_item(chat.project_id, str(args.get("item_id", "")))
        history = [f"- {e.get('kind')}: {e.get('message')}" for e in item.get("events", [])[-15:]]
        fields = {k: item.get(k) for k in ("item_id", "title", "kind", "status", "phase", "attempts", "branch", "pr_number", "pr_url", "url", "error")}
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

    def _assistant_approval(self, chat: Chat, event: dict, ask: dict, always_ask: bool = False) -> None:
        """Wait for the person to confirm. `ask` is the card the chat shows: title, ok label,
        and any of heading / markdown / code / note. Commands can be approved for the whole chat."""
        if chat.allow_all and not always_ask:
            return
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

    def _tool_create_issue(self, chat, project, workspace, args, event) -> str:
        title, body = " ".join(str(args.get("title", "")).split()), str(args.get("body", "")).strip()
        if not title:
            raise ValueError("The issue needs a title.")
        prd = args.get("kind") == "prd"
        # Filing work spends money, so "run everything in this chat" doesn't cover it.
        self._assistant_approval(chat, event, {"title": f"File this {'PRD' if prd else 'issue'} and hand it to the agents?", "heading": title,
                                               "markdown": body[:4000], "ok": "File it", "no": "Don't file"}, always_ask=True)
        made = self.factory_create_issue(chat.project_id, title, body, args.get("kind") == "prd", True)
        return f"Filed issue {made['item_id']} and queued it for the agents." + (f" {made['url']}" if made.get("url") else "")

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
