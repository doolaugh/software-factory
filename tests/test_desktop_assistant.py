"""The Factory assistant: the tool loop, with the model scripted and a local git repo as GitHub."""

import base64
import copy
import json
import subprocess
import threading
import time
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from desktop import assistant_api, setup_api
from desktop.assistant_api import AssistantApi


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def origin(tmp_path):
    """A bare repo with a main branch and one pull request ref."""
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    git(work, "config", "user.email", "t@example.com")
    git(work, "config", "user.name", "T")
    (work / "README.md").write_text("# Demo\nRun `python3 -m http.server`.\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "first")
    git(work, "checkout", "-qb", "factory/1-tetris")
    (work / "src").mkdir()
    (work / "src" / "game.js").write_text("const ROWS = 20;\nfunction drop() { return ROWS; }\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "Add tetris")
    git(work, "update-ref", "refs/pull/7/head", "HEAD")
    git(work, "checkout", "-q", "main")
    bare = tmp_path / "origin.git"
    git(tmp_path, "clone", "-q", "--mirror", str(work), str(bare))
    return tmp_path / "origin"


class Api(AssistantApi):
    def __init__(self, repo_url, script):
        self.settings, self.script, self.sent = {"region": "us-west-2"}, list(script), []
        self.project = {"id": "demo", "repo_url": str(repo_url), "base_branch": "main"}

    def _config(self):
        return self.settings

    def _save_config(self, **fields):
        self.settings.update(fields)

    def _assistant_project(self, project_id):
        return self.project

    def factory_board(self, project_id):
        return {"items": [{"item_id": "1", "status": "IN_REVIEW", "phase": None, "kind": "task", "title": "Tetris",
                           "branch": "factory/1-tetris", "pr_number": 7}]}

    def _assistant_converse(self, model_id, system, messages, on_text, should_stop, on_tool=None, on_usage=None):
        self.sent.append((model_id, system, [dict(m) for m in messages]))
        content = self.script.pop(0)
        for block in content:
            if "text" in block:
                on_text(block["text"])
        return {"role": "assistant", "content": content}, "tool_use" if any("toolUse" in b for b in content) else "end_turn"


def use(name, **args):
    return {"toolUse": {"toolUseId": f"t-{name}-{len(args)}-{time.time_ns()}", "name": name, "input": args}}


@pytest.fixture(autouse=True)
def local_state(tmp_path, monkeypatch):
    monkeypatch.setattr(assistant_api, "WORKSPACES", tmp_path / "workspaces")
    monkeypatch.setattr(assistant_api, "CHATS", tmp_path / "chats")
    monkeypatch.setattr(assistant_api.secrets, "github_token", lambda project=None: "")
    monkeypatch.setattr(AssistantApi, "_assistant_chats", {})
    monkeypatch.setattr(AssistantApi, "_assistant_uncached", set())
    monkeypatch.setattr(AssistantApi, "_assistant_unforced", set())


def finish(api, timeout=20):
    deadline = time.time() + timeout
    while api.assistant_poll("demo")["running"]:
        assert time.time() < deadline, "the assistant never finished"
        time.sleep(0.02)
    return api.assistant_poll("demo")["events"]


def results(api):
    """The tool results the model was sent, in order."""
    return [b["toolResult"] for _, _, messages in api.sent[-1:] for m in messages if m["role"] == "user"
            for b in m["content"] if "toolResult" in b]


def test_checks_out_a_pull_request_and_reads_the_code(origin):
    api = Api(origin, [
        [{"text": "Looking."}, use("factory_items")],
        [use("checkout", pull_request=7)],
        [use("read_file", path="src/game.js"), use("search", pattern="ROWS"), use("read_file", path="../../etc/passwd")],
        [{"text": "It drops by `ROWS`."}],
    ])
    api.assistant_send("demo", "how does tetris drop pieces?")
    events = finish(api)

    assert [e["type"] for e in events] == ["user", "text", "tool", "tool", "tool", "tool", "tool", "text"]
    assert events[-1]["text"] == "It drops by `ROWS`."
    items, checkout, read, search, escape = results(api)
    assert "PR #7" in items["content"][0]["text"]
    assert "Add tetris" in checkout["content"][0]["text"] and "src/game.js" in checkout["content"][0]["text"]
    assert "const ROWS = 20;" in read["content"][0]["text"]
    assert "src/game.js:1:" in search["content"][0]["text"]
    assert escape["status"] == "error" and "outside the checkout" in escape["content"][0]["text"]
    assert [e["state"] for e in events if e["type"] == "tool"] == ["done", "done", "done", "done", "failed"]
    # The system prompt tells the model where it is once something is checked out.
    assert "nothing checked out yet" in api.sent[0][1] and "Add tetris" in api.sent[-1][1]
    assert api.assistant_open("demo")["checked_out"] is True

    # The conversation survives a restart, and stays valid to send to Bedrock.
    AssistantApi._assistant_chats.clear()
    reopened = api.assistant_open("demo")
    assert reopened["events"][-1]["text"] == "It drops by `ROWS`." and not reopened["running"]
    api.script = [[{"text": "Yes."}]]
    api.assistant_send("demo", "sure?")
    finish(api)
    roles = [m["role"] for m in api.sent[-1][2]]
    assert roles == ["user", "assistant", "user", "assistant", "user", "assistant", "user", "assistant", "user"]


def test_commands_wait_for_approval(origin):
    api = Api(origin, [
        [use("checkout")],
        [use("run_command", command="echo hello > made.txt && cat made.txt")],
        [use("run_command", command="echo second")],
        [use("run_command", command="echo third")],
        [{"text": "Done."}],
    ])
    api.assistant_send("demo", "run it")

    def pending(skip=""):
        deadline = time.time() + 20
        while time.time() < deadline:
            waiting = [e for e in api.assistant_poll("demo")["events"] if e["type"] == "tool" and e["state"] == "pending" and e["id"] != skip]
            if waiting:
                return waiting[0]
            time.sleep(0.02)
        raise AssertionError("no command asked for approval")

    first = pending()
    assert first["summary"] == "echo hello > made.txt && cat made.txt" and first["ask"]["code"] == first["summary"] and first["ask"]["always"]
    assert not (assistant_api.WORKSPACES / "demo" / "made.txt").exists()     # nothing ran yet
    api.assistant_approve("demo", first["id"], "deny")
    second = pending(skip=first["id"])
    assert second["summary"] == "echo second"
    api.assistant_approve("demo", second["id"], "always")                    # the third runs without asking
    events = finish(api)

    _, denied, ran, auto = results(api)
    assert denied["status"] == "error" and "declined" in denied["content"][0]["text"]
    assert "exit code 0" in ran["content"][0]["text"] and "second" in ran["content"][0]["text"]
    assert "third" in auto["content"][0]["text"]
    assert [e["state"] for e in events if e["type"] == "tool"] == ["done", "declined", "done", "done"]
    assert not (assistant_api.WORKSPACES / "demo" / "made.txt").exists()


def test_the_command_shell_is_one_this_machine_has(tmp_path, monkeypatch):
    present = {"/bin/zsh", "/bin/bash", "/bin/sh"}
    monkeypatch.setattr(assistant_api.os.path, "isfile", lambda path: str(path) in present)
    monkeypatch.setattr(assistant_api.os, "access", lambda path, mode: True)

    monkeypatch.delenv("SHELL", raising=False)
    assert assistant_api._shell() == "/bin/zsh"                 # a Mac: zsh stays the choice
    monkeypatch.setenv("SHELL", "/bin/bash")
    assert assistant_api._shell() == "/bin/bash"                # the person's own shell wins
    monkeypatch.setenv("SHELL", str(tmp_path / "gone"))
    assert assistant_api._shell() == "/bin/zsh"                 # ...unless it points at nothing

    present.discard("/bin/zsh")                                 # the sandbox image: no zsh
    assert assistant_api._shell() == "/bin/bash"
    monkeypatch.delenv("SHELL")
    assert assistant_api._shell() == "/bin/bash"
    present.discard("/bin/bash")
    assert assistant_api._shell() == "/bin/sh"


def test_background_commands_are_tracked_and_stopped(origin):
    api = Api(origin, [
        [use("checkout")],
        [use("run_command", command="echo serving; sleep 60", background=True)],
        [use("process_output", process_id="p1"), use("open_url", url="http://localhost:8000/"), use("open_url", url="https://evil.example/")],
        [{"text": "Up."}],
    ])
    opened = []
    assistant_api.webbrowser.open = opened.append
    api.assistant_chat = api._assistant_chat("demo")
    api.assistant_chat.allow_all = True
    api.assistant_send("demo", "start it")
    finish(api, timeout=30)

    _, started, output, ok, refused = results(api)
    assert "Started as p1" in started["content"][0]["text"] and "serving" in started["content"][0]["text"]
    assert "still running" in output["content"][0]["text"]
    assert opened == ["http://localhost:8000/"] and refused["status"] == "error"
    proc = api.assistant_chat.procs["p1"]["proc"]
    assert proc.poll() is None
    api.assistant_reset("demo")
    proc.wait(timeout=5)
    assert api.assistant_open("demo")["events"] == []


def test_a_model_error_lands_in_the_chat_and_the_next_message_still_sends(origin):
    api = Api(origin, [])

    def boom(*args, **kwargs):
        raise RuntimeError("no such model")
    api._assistant_converse = boom
    api.assistant_send("demo", "hello")
    events = finish(api)
    assert events[-1]["type"] == "error" and "no such model" in events[-1]["text"]

    del api._assistant_converse
    api.script = [[{"text": "Hi."}]]
    api.assistant_send("demo", "again")
    finish(api)
    sent = api.sent[-1][2]
    assert [m["role"] for m in sent] == ["user"] and [b["text"] for b in sent[0]["content"]] == ["hello", "again"]
    with pytest.raises(ValueError):
        api.assistant_send("demo", "  ")


def test_model_setting(origin):
    api = Api(origin, [])
    assert api.assistant_open("demo")["model_id"] == "us.anthropic.claude-sonnet-5"
    assert api.assistant_set_model(" us.anthropic.claude-opus-5-5 ") == "us.anthropic.claude-opus-5-5"
    with pytest.raises(ValueError):
        api.assistant_set_model("not a model id!")
    assert api.assistant_set_model("") == "us.anthropic.claude-sonnet-5"      # back to the default


class Bedrock:
    """What the model picker lists from: Bedrock's Anthropic models and inference profiles, or an error."""

    FOUNDATION = [
        {"modelId": "anthropic.claude-sonnet-4-5-20250929-v1:0", "modelName": "Claude Sonnet 4.5", "modelLifecycle": {"status": "LEGACY"}},
        {"modelId": "anthropic.claude-opus-4-1-20250805-v1:0", "modelName": "Claude Opus 4.1"},          # too old for the list
        {"modelId": "anthropic.claude-opus-5-5", "modelName": "Claude Opus 5.5"},
        {"modelId": "anthropic.claude-sonnet-5", "modelName": "Claude Sonnet 5"},
        {"modelId": "anthropic.claude-sonnet-5-5", "modelName": "Claude Sonnet 5.5"},
        {"modelId": "anthropic.claude-fable-5-2", "modelName": "Claude Fable 5.2"},
        {"modelId": "anthropic.claude-haiku-5-5", "modelName": "Claude Haiku 5.5"},
    ]
    PROFILES = [{"inferenceProfileId": f"{scope}.{m['modelId']}"} for m in FOUNDATION[:-1] for scope in ("us", "global")] + [
        {"inferenceProfileId": "global.anthropic.claude-haiku-5-5"}]

    def __init__(self, error=None):
        self.error = error

    def list_foundation_models(self, **_):
        if self.error:
            raise self.error
        return {"modelSummaries": self.FOUNDATION}

    def list_inference_profiles(self, nextToken=None, **_):          # two pages
        half = len(self.PROFILES) // 2
        return {"inferenceProfileSummaries": self.PROFILES[half:]} if nextToken else {
            "inferenceProfileSummaries": self.PROFILES[:half], "nextToken": "more"}


def test_the_model_picker_lists_every_model_whichever_is_in_use(origin, monkeypatch):
    monkeypatch.setattr(assistant_api.boto3, "client", lambda service, **_: Bedrock())
    api = Api(origin, [])
    api.settings["model_id"] = "us.anthropic.claude-fable-5-2"
    got = api.assistant_models()
    # One entry per model from 4.5 on, most capable family first and newest first within it,
    # with what the labels are made of: the same list a project's Configuration offers.
    assert got["error"] == "" and [(m["id"], m["name"]) for m in got["models"]] == [
        ("us.anthropic.claude-fable-5-2", "Claude Fable 5.2"),
        ("us.anthropic.claude-opus-5-5", "Claude Opus 5.5"),
        ("us.anthropic.claude-sonnet-5-5", "Claude Sonnet 5.5"),
        ("us.anthropic.claude-sonnet-5", "Claude Sonnet 5"),
        ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "Claude Sonnet 4.5"),
        ("global.anthropic.claude-haiku-5-5", "Claude Haiku 5.5"),
    ]
    assert got["models"] == setup_api.claude_models(Bedrock.FOUNDATION, Bedrock.PROFILES, "us-west-2")
    assert got["models"][4]["legacy"] and got["models"][5]["scope"] == "global"
    assert all(m["provider"] == "anthropic" for m in got["models"])
    # Until a model is chosen for the assistant it follows the agents' one: the picker's "Default model".
    opened = api.assistant_open("demo")
    assert (opened["model_id"], opened["assistant_model_id"], opened["default_model_id"]) == (
        "us.anthropic.claude-fable-5-2", "", "us.anthropic.claude-fable-5-2")


class BedrockWithGpt(Bedrock):
    """Bedrock in an account that is also offered OpenAI's models. It keeps the providers it was asked for
    and, like Bedrock above, answers every one of them with the whole list."""

    FOUNDATION = Bedrock.FOUNDATION + [
        {"modelId": "openai.gpt-5.4", "modelName": "GPT 5.4", "inputModalities": ["TEXT", "IMAGE"], "modelLifecycle": {"status": "LEGACY"}},   # named with a space
        {"modelId": "openai.gpt-6.2-sol", "modelName": "GPT-6.2 Sol", "inputModalities": ["TEXT", "IMAGE"]},
        {"modelId": "openai.gpt-7.3-nova", "modelName": "GPT-7.3 Nova", "inputModalities": ["TEXT", "IMAGE"]},
        {"modelId": "openai.gpt-6.2-text", "modelName": "GPT-6.2 Text", "inputModalities": ["TEXT"]},              # takes no screenshots
        {"modelId": "openai.gpt-oss-safeguard-20b", "modelName": "GPT OSS Safeguard", "inputModalities": ["TEXT", "IMAGE"]},
    ]
    PROFILES = Bedrock.PROFILES + [{"inferenceProfileId": f"{scope}.{m}"} for scope in ("us", "global") for m in (
        "openai.gpt-5.4", "openai.gpt-6.2-sol", "openai.gpt-6.2-text", "openai.gpt-oss-safeguard-20b")] + [
        {"inferenceProfileId": "global.openai.gpt-7.3-nova"}]

    def __init__(self, error=None):
        super().__init__(error)
        self.providers = []

    def list_foundation_models(self, byProvider=None, **_):
        self.providers.append(byProvider)
        return super().list_foundation_models()


def test_the_chat_and_setup_list_the_same_models_claude_and_then_gpt(origin, monkeypatch):
    bedrock = BedrockWithGpt()
    monkeypatch.setattr(assistant_api.boto3, "client", lambda service, **_: bedrock)
    api = Api(origin, [])
    got = api.assistant_models()
    assert bedrock.providers == ["Anthropic", "OpenAI", "Amazon"]
    # The Claude models are what they are in an account with no OpenAI ones, and the GPT ones follow, newest first.
    claude = setup_api.claude_models(Bedrock.FOUNDATION, Bedrock.PROFILES, "us-west-2")
    assert got["error"] == "" and got["models"][:6] == claude and all(m["provider"] == "anthropic" for m in claude)
    assert [(m["id"], m["name"], m["family"], m["provider"], m["scope"], m["legacy"]) for m in got["models"][6:]] == [
        ("global.openai.gpt-7.3-nova", "GPT-7.3 Nova", "gpt", "openai", "global", False),
        ("us.openai.gpt-6.2-sol", "GPT-6.2 Sol", "gpt", "openai", "us", False),
        ("us.openai.gpt-5.4", "GPT-5.4", "gpt", "openai", "us", True),
    ]

    class Setup(setup_api.SetupApi):
        def _config(self):
            return dict(api.settings)

    listed = Setup().setup_models()
    assert listed["models"] == got["models"] and listed["error"] == ""
    assert listed["current"] == "us.anthropic.claude-sonnet-5"          # the default is still Claude


class BedrockWithErgo(BedrockWithGpt):
    """Bedrock as it lists Amazon Ergo: two inference profiles and no foundation model summary. Amazon's other
    models have both."""

    FOUNDATION = BedrockWithGpt.FOUNDATION + [
        {"modelId": "amazon.nova-pro-v1:0", "modelName": "Nova Pro", "inputModalities": ["TEXT", "IMAGE"], "inferenceTypesSupported": ["ON_DEMAND"]}]
    PROFILES = BedrockWithGpt.PROFILES + [{"inferenceProfileId": i, "status": "ACTIVE"} for i in (
        "us.amazon.ergo-1.0", "global.amazon.ergo-1.0", "us.amazon.nova-pro-v1:0")]


def test_the_chat_and_setup_list_the_same_models_ergo_included(origin, monkeypatch):
    bedrock = BedrockWithErgo()
    monkeypatch.setattr(assistant_api.boto3, "client", lambda service, **_: bedrock)
    api = Api(origin, [])
    got = api.assistant_models()
    assert bedrock.providers == ["Anthropic", "OpenAI", "Amazon"]
    # Ergo is last, after what the list is without it.
    before = setup_api.bedrock_models(BedrockWithGpt.FOUNDATION, BedrockWithGpt.PROFILES, "us-west-2")
    assert got["error"] == "" and len(before) == 9 and got["models"] == before + [
        {"id": "us.amazon.ergo-1.0", "name": "Amazon Ergo 1.0", "family": "ergo", "version": "1.0", "scope": "us", "legacy": False,
         "provider": "amazon"}]

    class Setup(setup_api.SetupApi):
        def _config(self):
            return dict(api.settings)

    listed = Setup().setup_models()
    assert listed["models"] == got["models"] and listed["error"] == ""
    assert listed["current"] == "us.anthropic.claude-sonnet-5"          # the default is still Claude
    # Its id is one the chat takes like any other.
    assert api.assistant_set_model("us.amazon.ergo-1.0") == "us.amazon.ergo-1.0" == api.settings["assistant_model_id"]


def test_the_chosen_model_is_saved_and_used_and_the_default_clears_it(origin):
    api = Api(origin, [[{"text": "Hello."}], [{"text": "Hello again."}]])
    api.settings["model_id"] = "us.anthropic.claude-fable-5-2"
    # An id the list doesn't have (an older model, through its global profile) is kept and reported as chosen.
    assert api.assistant_set_model("global.anthropic.claude-opus-4-1-20250805-v1:0") == "global.anthropic.claude-opus-4-1-20250805-v1:0"
    assert api.settings["assistant_model_id"] == "global.anthropic.claude-opus-4-1-20250805-v1:0"
    opened = api.assistant_open("demo")
    assert (opened["model_id"], opened["assistant_model_id"], opened["default_model_id"]) == (
        "global.anthropic.claude-opus-4-1-20250805-v1:0", "global.anthropic.claude-opus-4-1-20250805-v1:0", "us.anthropic.claude-fable-5-2")
    api.assistant_send("demo", "hi")
    finish(api)
    assert api.sent[-1][0] == "global.anthropic.claude-opus-4-1-20250805-v1:0"
    # "Default model": nothing saved for the assistant, so it follows the agents' model again.
    assert api.assistant_set_model("") == "us.anthropic.claude-fable-5-2"
    assert api.settings["assistant_model_id"] == "" and api.assistant_open("demo")["assistant_model_id"] == ""
    api.assistant_send("demo", "hi again")
    finish(api)
    assert api.sent[-1][0] == "us.anthropic.claude-fable-5-2"


def test_the_model_picker_still_has_the_current_model_when_bedrock_cannot_be_listed(origin, monkeypatch):
    denied = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not allowed to list models"}}, "ListFoundationModels")
    monkeypatch.setattr(assistant_api.boto3, "client", lambda service, **_: Bedrock(denied))
    api = Api(origin, [])
    api.assistant_set_model("us.anthropic.claude-opus-5-5")
    assert api.assistant_models() == {"models": [], "error": "AccessDeniedException: not allowed to list models"}
    opened = api.assistant_open("demo")
    assert opened["assistant_model_id"] == "us.anthropic.claude-opus-5-5" and opened["default_model_id"] == "us.anthropic.claude-sonnet-5"
    assert api.assistant_set_model("eu.anthropic.claude-opus-5-5") == "eu.anthropic.claude-opus-5-5"       # an id can still be typed


def test_drafting_an_issue_from_a_description(origin):
    api = Api(origin, [])
    seen = {}

    def complete(model_id, system, messages, tools, tool_name):
        seen.update(system=system, text=messages[0]["content"][0]["text"], tool=tool_name)
        return {"title": "  Add a pause\nbutton ", "body": "Pause with P.\n\n- [ ] P toggles pause", "kind": "task"}
    api._assistant_complete = complete
    draft = api.assistant_draft_issue("demo", " let me pause the game ")
    assert draft == {"title": "Add a pause button", "body": "Pause with P.\n\n- [ ] P toggles pause", "kind": "task",
                     "depends_on": [], "model_id": "us.anthropic.claude-sonnet-5"}
    assert seen["text"] == "let me pause the game" and seen["tool"] == "draft_issue"
    assert "- #1 Tetris" in seen["system"]                    # what's already filed, with its id, so it isn't duplicated
    with pytest.raises(ValueError):
        api.assistant_draft_issue("demo", "  ")
    api._assistant_complete = lambda *a: {"title": "", "body": "x", "kind": "prd"}
    with pytest.raises(RuntimeError, match="draft"):
        api.assistant_draft_issue("demo", "something")


def test_the_chat_files_an_issue_only_after_confirmation(origin):
    api = Api(origin, [
        [use("create_issue", title="Add a pause button", body="Pause with P.", kind="task")],
        [use("create_issue", title="Add sound", body="Beep on line clear.")],
        [use("create_issue", title="Add a high score table", body="Top ten.", kind="prd")],
        [{"text": "Filed."}],
    ])
    filed = []
    linked = []

    def create(pid, title, body, prd, queue, depends_on=None):
        filed.append((pid, title, body, prd, queue))
        linked.append(depends_on)
        return {"item_id": "9", "url": "https://github.com/acme/web/issues/9"}
    api.factory_create_issue = create
    api._assistant_chat("demo").allow_all = True               # "run everything" covers commands, not filing work
    api.assistant_send("demo", "add a pause button and sound")

    def pending(skip=""):
        deadline = time.time() + 20
        while time.time() < deadline:
            waiting = [e for e in api.assistant_poll("demo")["events"] if e["type"] == "tool" and e["state"] == "pending" and e["id"] != skip]
            if waiting:
                return waiting[0]
            time.sleep(0.02)
        raise AssertionError("nothing asked for confirmation")

    first = pending()
    assert (first["ask"]["heading"], first["ask"]["markdown"], first["ask"]["always"]) == ("Add a pause button", "Pause with P.", False) and filed == []
    api.assistant_approve("demo", first["id"], "once")
    second = pending(skip=first["id"])
    api.assistant_approve("demo", second["id"], "deny")
    # The person can also keep it out of the queue: filed, but no agent starts on it.
    third = pending(skip=second["id"])
    assert (third["ask"]["ok"], third["ask"]["alt"]) == ("File and hand to agents", "File to backlog only")
    api.assistant_approve("demo", third["id"], "alt")
    finish(api)
    assert filed == [("demo", "Add a pause button", "Pause with P.", False, True), ("demo", "Add a high score table", "Top ten.", True, False)]
    assert not any(linked) and "work on it starts right away" in first["ask"]["note"]      # no dependencies: nothing to wait for
    told = [m["content"][0]["toolResult"] for _, _, messages in api.sent[-1:] for m in messages
            if m["role"] == "user" and "toolResult" in m["content"][0]]
    ok, declined, backlog = told
    assert ok["content"][0]["text"] == "Filed issue 9 and queued it for the agents. https://github.com/acme/web/issues/9"
    assert declined["status"] == "error"
    assert "in the backlog only" in backlog["content"][0]["text"] and "No agent is working on it" in backlog["content"][0]["text"]


def test_an_item_chat_sends_changes_to_a_sandbox_agent_and_never_edits_locally(origin):
    api = Api(origin, [
        [use("checkout", branch="factory/1-tetris")],
        [use("write_file", path="src/game.js", content="x")],            # tools the assistant no longer has
        [use("push", commit_message="nope")],
        [use("tell_agent", instructions="Merge origin/main into the branch and keep ROWS = 24.")],
        [{"text": "Sent."}],
    ])
    status, told = {"value": "IN_REVIEW"}, []
    api.factory_item = lambda pid, item_id: {"item_id": item_id, "title": "Tetris", "kind": "task", "status": status["value"],
                                             "branch": "factory/1-tetris", "pr_number": 7,
                                             "pr_url": "https://github.com/acme/web/pull/7", "body": "Build it."}
    api.factory_tell_agent = lambda pid, item_id, text: told.append((pid, item_id, text)) or {
        "how": "note" if status["value"] == "RUNNING" else "rework"}
    chat = api._assistant_chat("demo", "1")
    chat.allow_all = True                                   # covers commands; sending work to an agent still asks

    def confirm(ok="once"):
        deadline = time.time() + 30
        while True:
            assert time.time() < deadline, "nothing asked for confirmation"
            waiting = [e for e in api.assistant_poll("demo", 0, "1")["events"] if e["type"] == "tool" and e["state"] == "pending"]
            if waiting:
                api.assistant_approve("demo", waiting[0]["id"], ok, "1")
                return waiting[0]
            time.sleep(0.02)

    api.assistant_send("demo", "resolve the merge conflict", "1")
    asked = confirm()
    while api.assistant_poll("demo", 0, "1")["running"]:
        time.sleep(0.02)
    system = api.sent[0][1]
    assert "about one work item" in system and "Pull request: #7" in system and "Branch: factory/1-tetris" in system
    assert "never edit, commit or push" in system
    assert {t["toolSpec"]["name"] for t in assistant_api.TOOLS}.isdisjoint({"write_file", "edit_file", "push"})
    assert asked["name"] == "tell_agent" and asked["ask"]["title"] == "Send item 1 back to an agent with these instructions?"
    _, wrote, pushed, sent = results(api)
    assert wrote["status"] == "error" and pushed["status"] == "error" and "no tool named" in wrote["content"][0]["text"]
    assert told == [("demo", "1", "Merge origin/main into the branch and keep ROWS = 24.")]
    assert "queued for an agent to rework" in sent["content"][0]["text"]
    # Nothing changed on this Mac or on the remote.
    shown = subprocess.run(["git", "show", "factory/1-tetris:src/game.js"], cwd=origin.parent / "origin.git", capture_output=True, text=True).stdout
    assert shown == "const ROWS = 20;\nfunction drop() { return ROWS; }\n"

    # While an agent is working, the same request reaches it as a note; declining sends nothing.
    status["value"] = "RUNNING"
    api.script = [[use("tell_agent", instructions="Use the existing date helper.")], [{"text": "Noted."}],
                  [use("tell_agent", instructions="And rename it.")], [{"text": "OK."}]]
    api.assistant_send("demo", "tell it to use the date helper", "1")
    assert confirm()["ask"]["title"] == "Send this note to the agent working on item 1?"
    while api.assistant_poll("demo", 0, "1")["running"]:
        time.sleep(0.02)
    assert told[-1] == ("demo", "1", "Use the existing date helper.") and "note is on its way" in results(api)[-1]["content"][0]["text"]
    api.assistant_send("demo", "and rename it", "1")
    confirm("deny")
    while api.assistant_poll("demo", 0, "1")["running"]:
        time.sleep(0.02)
    assert len(told) == 2 and results(api)[-1]["status"] == "error"
    # The project's own chat is a separate conversation.
    assert api.assistant_open("demo")["events"] == [] and api.assistant_open("demo", "1")["events"]


class Closing(Api):
    """A project with an item in review that has a pull request (1), a failed item without one (5), an item an
    agent is working on (6) and a backlog issue the agents never had (8). Closing is recorded, not done."""

    def __init__(self, repo_url, script):
        super().__init__(repo_url, script)
        self.closed, self.refuse, self.pr_error = [], "", ""
        self.items = {"1": {"item_id": "1", "title": "Tetris", "status": "IN_REVIEW", "branch": "factory/1-tetris", "pr_number": 7,
                            "pr_url": "https://github.com/acme/demo/pull/7"},
                      "5": {"item_id": "5", "title": "Sound", "status": "FAILED"},
                      "6": {"item_id": "6", "title": "High scores", "status": "RUNNING", "pr_number": 9}}

    def factory_item(self, project_id, item_id):
        if item_id not in self.items:
            raise KeyError(f"There's no item '{item_id}' in '{project_id}'.")
        return self.items[item_id]

    def factory_board(self, project_id):
        return {"items": list(self.items.values())}

    def factory_issue(self, project_id, issue_id):
        # GitHub reads a pull request as an issue: 7 is item 1's, 12 is one somebody opened by hand.
        known = {"8": ("Write a changelog", "https://github.com/acme/demo/issues/8", False),
                 "7": ("Add Tetris", "https://github.com/acme/demo/pull/7", True),
                 "12": ("Bump a dependency", "https://github.com/acme/demo/pull/12", True)}
        if issue_id not in known:
            raise KeyError(f"The tracker has no issue '{issue_id}'.")
        title, url, pull_request = known[issue_id]
        return {"title": title, "body": "", "url": url, "labels": [], "open": True, "pull_request": pull_request}

    def factory_close_issue(self, project_id, issue_id, close_pr=False):
        if self.refuse:
            raise RuntimeError(self.refuse)
        assert issue_id not in ("7", "12"), "a pull request was closed as if it were an issue"
        self.closed.append((project_id, issue_id, close_pr))
        has_pr = bool(self.items.get(issue_id, {}).get("pr_number"))
        return {"closed": True, "pr_closed": close_pr and has_pr and not self.pr_error, "pr_error": self.pr_error if close_pr and has_pr else ""}


def next_card(api, seen, item=""):
    """The next confirmation card the chat shows that has not been handed out yet."""
    deadline = time.time() + 20
    while time.time() < deadline:
        for e in api.assistant_poll("demo", 0, item)["events"]:
            if e["type"] == "tool" and e["state"] == "pending" and e["id"] not in seen:
                seen.add(e["id"])
                return e
        time.sleep(0.02)
    raise AssertionError("nothing asked for confirmation")


def said(result):
    return result["content"][0]["text"]


def test_an_item_chat_closes_its_issue_only_after_confirmation_and_the_person_decides_about_the_pull_request(origin):
    api = Closing(origin, [
        [use("close_issue")],                       # the item this chat is about
        [use("close_issue", close_pr=True)],
        [use("close_issue", close_pr=False)],
        [use("close_issue")],
        [use("close_issue", item_id="1")],
        [{"text": "Done."}],
    ])
    api._assistant_chat("demo", "1").allow_all = True       # "run everything" covers commands, not closing
    seen = set()
    api.assistant_send("demo", "drop this one", "1")

    # The card names the issue and its pull request, and nothing is closed while it waits.
    card = next_card(api, seen, "1")
    ask = card["ask"]
    assert card["name"] == "close_issue" and (ask["title"], ask["heading"], ask["always"]) == ("Close issue #1?", "#1 Tetris", False)
    assert (ask["ok"], ask["alt"], ask["no"]) == ("Close issue and pull request #7", "Close issue only", "Keep it")
    assert "not planned" in ask["note"] and "Pull request #7" in ask["note"] and api.closed == []
    api.assistant_approve("demo", card["id"], "once", "1")
    # Asked to close the pull request too, the person can still keep it open...
    card = next_card(api, seen, "1")
    assert api.closed == [("demo", "1", True)]
    api.assistant_approve("demo", card["id"], "alt", "1")
    # ...and asked to leave it open, they can still close it: the button they press decides.
    card = next_card(api, seen, "1")
    assert api.closed[1:] == [("demo", "1", False)]
    assert (card["ask"]["ok"], card["ask"]["alt"]) == ("Close issue only", "Close issue and pull request #7")
    api.assistant_approve("demo", card["id"], "alt", "1")
    # Declining closes nothing.
    card = next_card(api, seen, "1")
    assert api.closed[2:] == [("demo", "1", True)]
    api.assistant_approve("demo", card["id"], "deny", "1")
    # A pull request that would not close is reported; the issue is closed all the same.
    card = next_card(api, seen, "1")
    assert len(api.closed) == 3
    api.pr_error = "GitHub answered 422"
    api.assistant_approve("demo", card["id"], "once", "1")
    while api.assistant_poll("demo", 0, "1")["running"]:
        time.sleep(0.02)

    assert api.closed[3:] == [("demo", "1", True)]
    both, issue_only, chosen, declined, half = results(api)
    assert "Closed issue #1 (Tetris)" in said(both) and "not planned" in said(both) and "status" not in both
    assert "Pull request #7 was closed too" in said(both) and "Both can be reopened" in said(both)
    assert "Pull request #7 was not closed, as the person chose" in said(issue_only) and "still open" in said(issue_only)
    assert "can be reopened in the tracker" in said(issue_only)
    assert "Pull request #7 was closed too" in said(chosen)
    assert declined["status"] == "error" and "nothing was closed" in said(declined)
    assert "Closed issue #1" in said(half) and "could not be closed and is still open (GitHub answered 422)" in said(half)
    events = api.assistant_poll("demo", 0, "1")["events"]
    assert [e["state"] for e in events if e["type"] == "tool"] == ["done", "done", "done", "declined", "done"]
    # The model is told about the tool and when to use it.
    assert "close_issue" in {t["toolSpec"]["name"] for t in assistant_api.TOOLS}
    system = api.sent[0][1]
    assert "- close_issue drops an item for good, after the person confirms" in system
    assert "only when the person asks to drop or close an item" in system


def test_the_chat_closes_a_named_issue_and_says_why_when_it_cannot(origin):
    api = Closing(origin, [
        [use("close_issue")],                       # the project's chat is about no item
        [use("close_issue", item_id="5")],          # an item without a pull request
        [use("close_issue", item_id="8")],          # a backlog issue: only the tracker knows it
        [use("close_issue", item_id="6")],          # an agent is working on it
        [use("close_issue", item_id="99")],         # no such issue
        [use("close_issue", item_id="1")],          # the tracker refuses once the person has confirmed
        [{"text": "Done."}],
    ])
    seen = set()
    api.assistant_send("demo", "close the sound issue, the changelog one, and the rest")

    card = next_card(api, seen)
    ask = card["ask"]
    assert (ask["title"], ask["heading"], ask["ok"], ask["always"]) == ("Close issue #5?", "#5 Sound", "Close issue", False)
    assert "alt" not in ask and "no pull request" in ask["note"] and api.closed == []
    api.assistant_approve("demo", card["id"], "once")
    card = next_card(api, seen)
    assert card["ask"]["heading"] == "#8 Write a changelog" and "alt" not in card["ask"]
    api.assistant_approve("demo", card["id"], "once")
    # The working item and the unknown one never get as far as a card; the next one is item 1's.
    card = next_card(api, seen)
    assert card["ask"]["heading"] == "#1 Tetris" and api.closed == [("demo", "5", False), ("demo", "8", False)]
    api.refuse = "This project's tracker can't close issues from here. Close this one in the tracker."
    api.assistant_approve("demo", card["id"], "once")
    finish(api)

    assert api.closed == [("demo", "5", False), ("demo", "8", False)]
    which, no_pr, backlog, working, unknown, refused = results(api)
    assert which["status"] == "error" and "Say which item to close (item_id)" in said(which)
    assert "Closed issue #5 (Sound)" in said(no_pr) and "had no pull request" in said(no_pr) and "can be reopened in the tracker" in said(no_pr)
    assert "Closed issue #8 (Write a changelog)" in said(backlog)
    assert working["status"] == "error" and "An agent is working on item #6 right now, so nothing was closed" in said(working)
    assert unknown["status"] == "error" and "There is no item or issue #99" in said(unknown)
    assert refused["status"] == "error" and said(refused) == api.refuse


def test_the_agents_refusal_reaches_the_chat_when_one_picks_the_item_up_after_the_card_was_shown(origin):
    api = Closing(origin, [[use("close_issue", item_id="5")], [{"text": "It is being worked on."}]])
    api.assistant_send("demo", "close the sound issue")
    card = next_card(api, set())
    api.refuse = "An agent is working on that item right now. Pause the project, then close it once it stops."
    api.assistant_approve("demo", card["id"], "once")
    finish(api)
    refused, = results(api)
    assert api.closed == [] and refused["status"] == "error" and said(refused) == api.refuse


def test_a_pull_requests_number_is_refused_instead_of_closed_as_an_issue(origin):
    """GitHub numbers pull requests with its issues and reads one as an issue. Closing "issue 7" where 7 is
    item 1's pull request would close the pull request, leave issue 1 open and the item in review."""
    api = Closing(origin, [
        [use("close_issue", item_id="7")],          # item 1's pull request: a misread id
        [use("close_issue", item_id="12")],         # a pull request no item has
        [use("close_issue", item_id="1")],          # what was meant
        [{"text": "Done."}],
    ])
    seen = set()
    api.assistant_send("demo", "close the Tetris one")

    # Neither pull request gets a card; the first one asked about is the issue's own.
    card = next_card(api, seen)
    assert (card["ask"]["title"], card["ask"]["heading"]) == ("Close issue #1?", "#1 Tetris") and api.closed == []
    api.assistant_approve("demo", card["id"], "once")
    finish(api)

    assert api.closed == [("demo", "1", True)]
    theirs, nobodys, meant = results(api)
    assert theirs["status"] == "error" and "#7 is a pull request, not an issue, so nothing was closed" in said(theirs)
    assert "the pull request of item #1 (Tetris)" in said(theirs) and "close_issue with item_id 1" in said(theirs)
    assert nobodys["status"] == "error" and "#12 is a pull request, not an issue, so nothing was closed" in said(nobodys)
    assert "item #" not in said(nobodys) and "on GitHub" in said(nobodys)
    assert "Closed issue #1 (Tetris)" in said(meant)
    events = [e for e in api.assistant_poll("demo", 0)["events"] if e["type"] == "tool"]
    assert [e["state"] for e in events] == ["failed", "failed", "done"]


class Linking(Closing):
    """Closing's project, with an open item to wait for (2), a done one (3) and a cancelled one whose issue is open
    in the tracker again (4). The tracker also has a closed issue (9). Filing is recorded, not done."""

    def __init__(self, repo_url, script):
        super().__init__(repo_url, script)
        self.items.update({"2": {"item_id": "2", "title": "Add a pause button", "status": "READY"},
                           "3": {"item_id": "3", "title": "Add sound", "status": "DONE"},
                           "4": {"item_id": "4", "title": "Add  a\nhigh score table", "status": "CANCELLED"}})
        self.filed, self.made = [], {}

    def factory_issue(self, project_id, issue_id):
        if issue_id == "4":
            return {"title": self.items["4"]["title"], "body": "", "url": "", "labels": [], "open": True, "pull_request": False}
        if issue_id == "9":
            return {"title": "Old idea", "body": "", "url": "", "labels": [], "open": False, "pull_request": False}
        if issue_id == "500":
            raise RuntimeError("the tracker is down")
        return super().factory_issue(project_id, issue_id)

    def factory_create_issue(self, project_id, title, body, prd, queue, depends_on=None):
        self.filed.append((project_id, title, body, prd, queue, depends_on))
        return {"item_id": "20", "url": "https://github.com/acme/demo/issues/20", "queued": queue, "linked": list(depends_on or []),
                "unlinked": [], "refused": "", **self.made}


def test_the_chat_files_an_issue_with_its_dependencies_and_the_card_shows_them(origin):
    api = Linking(origin, [[use("create_issue", title="Pause on blur", body="Pause when the window loses focus.", depends_on=["2"])],
                           [use("create_issue", title="Show the scores", body="x" * 5000, depends_on=["#2", 8, "4", "2", " "])],
                           [{"text": "Filed."}]])
    seen = set()
    api.assistant_send("demo", "pause on blur, once the pause button is in")

    # The card names what the issue waits for, with titles, and nothing is filed while it waits.
    ask = (card := next_card(api, seen))["ask"]
    assert ask["heading"] == "Pause on blur" and ask["markdown"] == "**Waits for**\n\n- #2 Add a pause button\n\nPause when the window loses focus."
    assert "starts once the issues it waits for are done" in ask["note"] and api.filed == []
    api.assistant_approve("demo", card["id"], "once")
    # A backlog issue and an issue taken back from the agents are open issues too. The dependencies come first, so the
    # cut at 4000 characters takes the end of a long body and leaves them in view.
    ask = (card := next_card(api, seen))["ask"]
    assert ask["markdown"].startswith("**Waits for**\n\n- #2 Add a pause button\n- #8 Write a changelog\n- #4 Add a high score table\n\nxxx")
    assert len(ask["markdown"]) == 4000
    api.assistant_approve("demo", card["id"], "alt")
    finish(api)

    assert api.filed == [("demo", "Pause on blur", "Pause when the window loses focus.", False, True, ["2"]),
                         ("demo", "Show the scores", "x" * 5000, False, False, ["2", "8", "4"])]      # the body is filed whole, without them
    queued, backlog = results(api)
    assert said(queued) == ("Filed issue 20 and queued it for the agents. https://github.com/acme/demo/issues/20 It is linked in the "
                            "tracker to wait for #2. An agent starts it once everything it waits for is done.")
    assert "in the backlog only" in said(backlog) and said(backlog).endswith("It is linked in the tracker to wait for #2, #8, #4.")


def test_a_dependency_that_is_not_an_open_issue_is_refused_before_the_person_is_asked(origin):
    api = Linking(origin, [[use("create_issue", title="Pause on blur", body="b", depends_on=["2", "99", "3", "9", "7", "500"])],
                           [use("create_issue", title="Pause on blur", body="b", depends_on="2")],
                           [{"text": "Which issue did you mean?"}]])
    api.assistant_send("demo", "pause on blur, after the sound issue")
    events = finish(api)       # it finishes on its own: no card waited for an answer

    tools = [e for e in events if e["type"] == "tool"]
    assert [e["state"] for e in tools] == ["failed", "failed"] and not any(e.get("ask") for e in tools) and api.filed == []
    not_open, not_a_list = results(api)
    assert not_open["status"] == "error" and said(not_open).startswith("Nothing was filed and the person was not asked")
    for why in ("there is no issue #99 in this project", "item #3 is already done", "issue #9 is closed",
                "#7 is a pull request, not an issue", "issue #500 could not be read from the tracker (the tracker is down)"):
        assert why in said(not_open)
    assert "#2 " not in said(not_open)                      # the open one is not complained about
    assert not_a_list["status"] == "error" and "depends_on is a list of issue ids" in said(not_a_list)


def test_the_chat_says_when_a_dependency_link_could_not_be_set_and_the_issue_was_not_handed_over(origin):
    api = Linking(origin, [[use("create_issue", title="Pause on blur", body="b", depends_on=["2", "5"])],
                           [use("create_issue", title="Pause on blur", body="b", depends_on=["2", "5"])],
                           [use("create_issue", title="Pause on blur", body="b", depends_on=["2"])],
                           [{"text": "It is filed, but not linked."}]])
    seen = set()
    api.assistant_send("demo", "pause on blur, after the pause button and the sound fix")

    api.made = {"queued": False, "linked": ["2"], "unlinked": [{"id": "5", "reason": "the token may not set dependencies"}]}
    api.assistant_approve("demo", next_card(api, seen)["id"], "once")
    api.assistant_approve("demo", next_card(api, seen)["id"], "alt")
    card = next_card(api, seen)
    api.made = {"queued": False, "refused": "HTTPError: 403 Forbidden"}
    api.assistant_approve("demo", card["id"], "once")
    finish(api)

    unlinked, backlog, unlabelled = results(api)
    assert said(unlinked).startswith("Filed issue 20, but it was not handed to the agents, because it could not be linked in the "
                                     "tracker to wait for #5 (the token may not set dependencies).")
    assert "It is linked in the tracker to wait for #2." in said(unlinked) and "queued" not in said(unlinked)
    assert said(backlog).startswith("Filed issue 20 in the backlog only, as the person chose, so it was not handed to the agents. "
                                    "It could not be linked in the tracker to wait for #5 (the token may not set dependencies).")
    # Every link set, but the tracker would not take the label that hands the issue over: it is not queued either.
    assert said(unlabelled).startswith("Filed issue 20 and linked it in the tracker to wait for #2, but it was not handed to the agents")
    assert "HTTPError: 403 Forbidden" in said(unlabelled) and "queued" not in said(unlabelled)


def test_the_model_is_told_that_dependencies_are_a_field_and_not_body_text(origin):
    spec = next(t["toolSpec"] for t in assistant_api.TOOLS if t["toolSpec"]["name"] == "create_issue")
    schema = spec["inputSchema"]["json"]
    assert schema["properties"]["depends_on"]["type"] == "array" and schema["required"] == ["title", "body"]
    assert "depends_on" in spec["description"] and "not in the body" in spec["description"]
    api = Api(origin, [[{"text": "Hello."}]])
    api.assistant_send("demo", "hi")
    finish(api)
    system = api.sent[0][1]
    assert "give their ids in depends_on" in system and "Never write a dependency into the body" in system
    assert "is a field, depends_on, and not part of the body" in system


class Targeting(Linking):
    """Linking's project, filing with the signature `FactoryApi.factory_create_issue` has now. `targets` is the
    target branch each filed issue was given: None when the call did not name one."""

    def __init__(self, repo_url, script):
        super().__init__(repo_url, script)
        self.targets = []

    def factory_create_issue(self, project_id, title, body, prd, queue, depends_on=None, **more):
        assert set(more) <= {"target_branch"}
        self.targets.append(more.get("target_branch"))
        return super().factory_create_issue(project_id, title, body, prd, queue, depends_on=depends_on)


def test_the_model_can_name_a_target_branch_and_need_not(origin):
    spec = next(t["toolSpec"] for t in assistant_api.TOOLS if t["toolSpec"]["name"] == "create_issue")
    schema = spec["inputSchema"]["json"]
    branch = schema["properties"]["target_branch"]
    assert branch["type"] == "string" and schema["required"] == ["title", "body"]
    for told in ("instead of the project's base branch", "unless the person asked for a branch", "is created from the base branch"):
        assert told in branch["description"]
    assert "target_branch" in spec["description"]
    api = Api(origin, [[{"text": "Hello."}]])
    api.assistant_send("demo", "hi")
    finish(api)
    assert "name it in target_branch; otherwise leave that out" in api.sent[0][1]


def test_the_chat_files_an_issue_for_a_target_branch_and_the_card_names_it(origin):
    api = Targeting(origin, [[use("create_issue", title="Try the new renderer", body="Swap the renderer.", target_branch=" try-x ")],
                             [use("create_issue", title="Show the scores", body="x" * 5000, kind="prd", depends_on=["2"],
                                  target_branch="release/1.x")],
                             [{"text": "Filed."}]])
    seen = set()
    api.assistant_send("demo", "try the new renderer on try-x")

    # The card names the branch, and nothing is filed while it waits.
    ask = (card := next_card(api, seen))["ask"]
    assert ask["heading"] == "Try the new renderer" and ask["markdown"] == "**Target branch** try-x\n\nSwap the renderer."
    assert api.filed == []
    api.assistant_approve("demo", card["id"], "once")
    # The branch comes first, then what the issue waits for: the cut takes the end of a long body and leaves both in view.
    ask = (card := next_card(api, seen))["ask"]
    assert ask["markdown"].startswith("**Target branch** release/1.x\n\n**Waits for**\n\n- #2 Add a pause button\n\nxxx")
    assert len(ask["markdown"]) == 4000
    api.assistant_approve("demo", card["id"], "alt")
    finish(api)

    assert api.targets == ["try-x", "release/1.x"]
    assert api.filed == [("demo", "Try the new renderer", "Swap the renderer.", False, True, []),      # the body is filed without it
                         ("demo", "Show the scores", "x" * 5000, True, False, ["2"])]
    queued, backlog = results(api)
    assert said(queued) == ("Filed issue 20 and queued it for the agents. https://github.com/acme/demo/issues/20 It targets the "
                            "branch try-x: the work goes into try-x instead of the project's base branch.")
    assert "in the backlog only" in said(backlog) and "It targets the branch release/1.x" in said(backlog)


@pytest.mark.parametrize("unset", [{}, {"target_branch": ""}, {"target_branch": "  "}, {"target_branch": None}])
def test_an_issue_with_no_target_branch_is_filed_with_the_call_it_always_was(origin, unset):
    # Linking's factory_create_issue takes no target_branch: naming one in the call would fail.
    api = Linking(origin, [[use("create_issue", title="Pause on blur", body="Pause when the window loses focus.", depends_on=["2"], **unset)],
                           [{"text": "Filed."}]])
    seen = set()
    api.assistant_send("demo", "pause on blur, once the pause button is in")
    ask = (card := next_card(api, seen))["ask"]
    assert ask["markdown"] == "**Waits for**\n\n- #2 Add a pause button\n\nPause when the window loses focus."
    api.assistant_approve("demo", card["id"], "once")
    finish(api)

    assert api.filed == [("demo", "Pause on blur", "Pause when the window loses focus.", False, True, ["2"])]
    assert said(results(api)[0]) == ("Filed issue 20 and queued it for the agents. https://github.com/acme/demo/issues/20 It is linked "
                                     "in the tracker to wait for #2. An agent starts it once everything it waits for is done.")

    told = []
    api = Targeting(origin, [[use("create_issue", title="Pause on blur", body="b", **unset)], [{"text": "Filed."}]])
    api.factory_create_issue = lambda *args, **kwargs: told.append((args, kwargs)) or {"item_id": "20"}
    api.assistant_send("demo", "pause on blur")
    api.assistant_approve("demo", next_card(api, set())["id"], "once")
    finish(api)
    assert told == [(("demo", "Pause on blur", "b", False, True), {"depends_on": []})]


@pytest.mark.parametrize("name", ["try x", "-b", "a..b", "release/", "HEAD", "x.lock", ["try-x"], 7])
def test_a_target_branch_that_is_not_a_branch_name_is_refused_before_the_person_is_asked(origin, name):
    api = Targeting(origin, [[use("create_issue", title="Pause on blur", body="b", target_branch=name)],
                             [{"text": "Which branch did you mean?"}]])
    api.assistant_send("demo", "pause on blur, on the try branch")
    events = finish(api)       # it finishes on its own: no card waited for an answer

    tools = [e for e in events if e["type"] == "tool"]
    assert [e["state"] for e in tools] == ["failed"] and not any(e.get("ask") for e in tools)
    assert api.filed == [] and api.targets == []
    refused, = results(api)
    assert refused["status"] == "error" and said(refused).startswith("Nothing was filed and the person was not asked: target_branch ")
    assert repr(str(name)) in said(refused) and "is not a valid git branch name" in said(refused)


def test_a_conflicted_item_names_the_branch_its_pull_request_does_not_merge_into(origin):
    api = Closing(origin, [[{"text": "It conflicts."}]])
    api.project["base_branch"] = "develop"
    api.items["1"].update(conflicted=True, target_branch="try-x")
    api.items["6"].update(conflicted=True)                                 # no target of its own: the project's base branch
    api.items["5"].update(conflicted=False, target_branch="try-x")

    def facts(item_id):
        return api._assistant_item_context(api._assistant_chat("demo", item_id))

    assert "Merge conflict: the pull request does not merge cleanly into try-x\n" in facts("1")
    assert "Merge conflict: the pull request does not merge cleanly into develop\n" in facts("6")
    assert "Merge conflict" not in facts("5")
    for item_id in ("1", "5", "6"):
        assert "the base branch" not in facts(item_id)

    # The same facts are what the model is sent.
    api.assistant_send("demo", "why is this stuck?", "1")
    while api.assistant_poll("demo", 0, "1")["running"]:
        time.sleep(0.02)
    assert "Merge conflict: the pull request does not merge cleanly into try-x\n" in api.sent[0][1]


class Drafting(Linking):
    """Linking's project, whose backlog can be listed: issue 8, and item 2 once more, which is on the board already.
    The model's answer to a drafting call is `answer`, and `asked` is the system prompt it was sent."""

    def __init__(self, repo_url, answer):
        super().__init__(repo_url, [])
        self.answer, self.asked, self.backlog = answer, "", {"supported": True, "issues": [
            {"id": "8", "title": "Write a\nchangelog"}, {"id": "2", "title": "Add a pause button"}]}

    def factory_backlog(self, project_id):
        if isinstance(self.backlog, Exception):
            raise self.backlog
        return self.backlog

    def _assistant_complete(self, model_id, system, messages, tools, tool_name, max_tokens=2000):
        self.asked = system
        return self.answer


def issues_listed(system):
    """The open issues a drafting prompt lists, one line each."""
    return [line for line in system.splitlines() if line.startswith("- ")]


def test_a_draft_proposes_dependencies_and_keeps_only_the_open_issues_of_the_project(origin):
    api = Drafting(origin, {"title": "Pause on blur", "body": "Pause when the window loses focus.", "kind": "task",
                            "depends_on": ["2", "999"]})
    draft = api.assistant_draft_issue("demo", "pause when the window loses focus, once the pause button is in")
    assert draft == {"title": "Pause on blur", "body": "Pause when the window loses focus.", "kind": "task",
                     "depends_on": ["2"], "model_id": "us.anthropic.claude-sonnet-5"}

    # The prompt lists the open issues with their ids: the board's items that are not finished or cancelled, then the backlog.
    assert "Open issues of this project, each with its id" in api.asked
    assert issues_listed(api.asked) == ["- #1 Tetris", "- #5 Sound", "- #6 High scores", "- #2 Add a pause button", "- #8 Write a changelog"]

    # A backlog issue can be waited for too. Ids are read as people and models write them, and each is kept once.
    api.answer = {**api.answer, "depends_on": ["#8", 2, " 2 ", "3", "4", "", None]}
    assert api.assistant_draft_issue("demo", "pause on blur")["depends_on"] == ["8", "2"]
    # A done item (3) and a cancelled one (4) are not open, and an answer that is not a list names nothing.
    for nothing in (["3", "4"], [], None, "2", {"2": True}):
        api.answer = {**api.answer, "depends_on": nothing}
        assert api.assistant_draft_issue("demo", "pause on blur")["depends_on"] == []
    del api.answer["depends_on"]
    assert api.assistant_draft_issue("demo", "pause on blur")["depends_on"] == []


def test_a_draft_proposes_no_dependencies_where_the_tracker_cannot_record_them(origin, monkeypatch):
    api = Drafting(origin, {"title": "Pause on blur", "body": "Pause.", "kind": "task", "depends_on": ["2", "8"]})
    assert api.assistant_draft_issue("demo", "pause on blur")["depends_on"] == ["2", "8"]
    with monkeypatch.context() as patch:
        patch.setattr(assistant_api.trackers.TRACKERS["github"], "can_depend", False)
        assert api.assistant_draft_issue("demo", "pause on blur")["depends_on"] == []
        assert "- #2 Add a pause button" in api.asked            # still listed, so that it is not filed twice
    # A tracker of a kind the factory has no adapter for cannot record them either.
    api.project["tracker"] = {"type": "trello"}
    assert api.assistant_draft_issue("demo", "pause on blur")["depends_on"] == []
    api.project["tracker"] = {"type": "jira"}
    assert api.assistant_draft_issue("demo", "pause on blur")["depends_on"] == ["2", "8"]


def test_the_list_of_open_issues_is_best_effort_and_has_a_cap(origin):
    api = Drafting(origin, {"title": "Pause on blur", "body": "Pause.", "kind": "task", "depends_on": ["2", "8"]})
    # A backlog that cannot be listed, or a tracker that does not answer: the board alone.
    for backlog in ({"supported": False, "issues": []}, {"supported": True, "error": "GitHub said no", "issues": []},
                    RuntimeError("the tracker is down")):
        api.backlog = backlog
        assert api.assistant_draft_issue("demo", "pause on blur")["depends_on"] == ["2"]
        assert issues_listed(api.asked) == ["- #1 Tetris", "- #5 Sound", "- #6 High scores", "- #2 Add a pause button"]
    # No board: nothing is listed, nothing is proposed, and the draft is still made.
    api.factory_board = lambda project_id: 1 / 0
    draft = api.assistant_draft_issue("demo", "pause on blur")
    assert (draft["title"], draft["depends_on"]) == ("Pause on blur", []) and issues_listed(api.asked) == []
    assert "Open issues of this project" not in api.asked

    # A long board is cut, the backlog after it: the prompt stays short.
    del api.factory_board
    api.items = {str(n): {"item_id": str(n), "title": f"Item {n}", "status": "READY"} for n in range(100, 100 + assistant_api.MAX_FILED - 1)}
    api.backlog = {"supported": True, "issues": [{"id": "8", "title": "Write a changelog"}, {"id": "9", "title": "Old idea"}]}
    api.assistant_draft_issue("demo", "pause on blur")
    listed = issues_listed(api.asked)
    assert len(listed) == assistant_api.MAX_FILED and listed[0] == "- #100 Item 100" and listed[-1] == "- #8 Write a changelog"


def test_the_drafting_model_is_told_that_dependencies_are_a_field_and_not_body_text(origin):
    schema = assistant_api.DRAFT_TOOL["toolSpec"]["inputSchema"]["json"]
    assert schema["properties"]["depends_on"]["type"] == "array" and schema["properties"]["depends_on"]["items"] == {"type": "string"}
    assert "Usually empty" in schema["properties"]["depends_on"]["description"] and schema["required"] == ["title", "body", "kind"]
    assert "is a field, depends_on, and not part of the body" in assistant_api.DRAFT_SYSTEM
    assert "Never write a dependency into the body" in assistant_api.DRAFT_SYSTEM
    assert "only ids from the list of this project's open issues" in assistant_api.DRAFT_SYSTEM
    api = Drafting(origin, {"title": "Pause on blur", "body": "Pause.", "kind": "task"})
    api.assistant_draft_issue("demo", "pause on blur")
    assert "Never write a dependency into the body" in api.asked and api.asked.index("depends_on") < api.asked.index("- #1 Tetris")


class Batch(Drafting):
    """Drafting's project after a short conversation, so that it can be turned into issues. Each issue filed gets
    the next id from 21 on. A title in `refuse` cannot be filed, and `made` has what filing a title reports."""

    def __init__(self, repo_url, drafts=()):
        super().__init__(repo_url, {"issues": list(drafts)})
        self.refuse, self.made = set(), {}
        self.script = [[{"text": "Both make sense."}]]
        self.assistant_send("demo", "add a pause button, and pause when the window loses focus")
        finish(self)

    def factory_create_issue(self, project_id, title, body, prd, queue, depends_on=None):
        if title in self.refuse:
            raise RuntimeError("GitHub said no")
        self.filed.append((title, depends_on))
        return {"item_id": str(20 + len(self.filed)), "url": "", "queued": queue, "linked": list(depends_on or []), "unlinked": [],
                "refused": "", **self.made.get(title, {})}

    def note(self):
        """What filing left in the chat: the note the person sees, and what the assistant is told."""
        return self.assistant_poll("demo")["events"][-1]["text"], self._assistant_chat("demo").messages[-1]["content"][-1]["text"]


def draft(key, title, *depends_on, **more):
    return {"key": key, "title": title, "body": f"{title}.", "kind": "task", "depends_on": list(depends_on), **more}


def waits(drafted):
    """What each draft waits for, by its key: the open issues, then the other drafts."""
    return {d["key"]: (d["depends_on"], d["depends_on_drafts"]) for d in drafted["issues"]}


def test_the_model_that_drafts_from_a_conversation_is_told_about_keys_and_dependencies(origin):
    items = assistant_api.DRAFTS_TOOL["toolSpec"]["inputSchema"]["json"]["properties"]["issues"]["items"]
    assert sorted(items["properties"]) == ["body", "depends_on", "key", "kind", "title"]
    assert items["required"] == ["key", "title", "body", "kind"] and items["properties"]["key"]["type"] == "string"
    assert items["properties"]["depends_on"]["type"] == "array" and items["properties"]["depends_on"]["items"] == {"type": "string"}
    assert "keys of other issues in this answer" in items["properties"]["depends_on"]["description"]
    assert "Usually empty" in items["properties"]["depends_on"]["description"]
    # The single draft's tool is as it was: it has no batch to name.
    assert "key" not in assistant_api.DRAFT_TOOL["toolSpec"]["inputSchema"]["json"]["properties"]

    api = Batch(origin, [draft("pause", "Add a pause button")])
    api.assistant_draft_issues("demo")
    assert "Give each issue a key" in api.asked and "is a field, depends_on, and not part of the body" in api.asked
    assert "Never write a dependency into a body" in api.asked
    assert "either an id from the list of this project's open issues below, or the key of another issue in your answer" in api.asked
    assert api.asked.index("depends_on") < api.asked.index("- #2 Add a pause button") and "- #8 Write a changelog" in api.asked


def test_drafts_from_a_conversation_say_which_open_issues_and_which_other_drafts_they_wait_for(origin):
    api = Batch(origin, [
        draft("blur", "Pause on blur", "button", "#8", 2, " 2 ", "999", "3", "4", "nothing", "blur", "", None),
        draft("button", "Add a pause button", "2"),
        draft("sound", "Mute while paused", "blur", "button", "blur"),
        draft("gone", " ", "2"),                                            # no title: not a draft
        draft("docs", "Describe pausing", "gone", body="How to pause.", kind="prd"),
    ])
    drafted = api.assistant_draft_issues("demo")
    assert drafted["model_id"] == "us.anthropic.claude-sonnet-5" and api.filed == []
    assert [d["key"] for d in drafted["issues"]] == ["blur", "button", "sound", "docs"]      # in the order drafted
    assert drafted["issues"][3] == {"key": "docs", "title": "Describe pausing", "body": "How to pause.", "kind": "prd",
                                    "depends_on": [], "depends_on_drafts": []}
    # A key of the batch is that draft. Any other entry is an id, read as people and models write one and kept once,
    # if it is an open issue of the project: not one that does not exist (999), is done (3) or was cancelled (4).
    # A draft does not wait for itself, for a key no draft has, or for one that was not kept.
    assert waits(drafted) == {"blur": (["8", "2"], ["button"]), "button": (["2"], []), "sound": ([], ["blur", "button"]), "docs": ([], [])}
    # The titles of the open issues waited for, for the person to read.
    assert drafted["open_issues"] == {"8": "Write a changelog", "2": "Add a pause button"}

    # A cycle is cut where it would close, so every draft can still start.
    api.answer = {"issues": [draft("a", "A", "c"), draft("b", "B", "a"), draft("c", "C", "b", "2")]}
    assert waits(api.assistant_draft_issues("demo")) == {"a": ([], ["c"]), "b": ([], ["a"]), "c": (["2"], [])}
    # A draft without a key, or with one another draft has, gets its own. The key names the draft that had it first.
    api.answer = {"issues": [draft("", "A"), draft("x", "B"), draft("x", "C", "x"), {"title": "D", "depends_on": "x"}, "E"]}
    drafted = api.assistant_draft_issues("demo")
    keys = [d["key"] for d in drafted["issues"]]
    assert len(set(keys)) == 4 and keys[1] == "x" and all(keys)
    assert [d["depends_on_drafts"] for d in drafted["issues"]] == [[], [], ["x"], []] and drafted["open_issues"] == {}


def test_drafts_from_a_conversation_carry_no_dependencies_where_the_tracker_cannot_record_them(origin, monkeypatch):
    api = Batch(origin, [draft("button", "Add a pause button", "2"), draft("blur", "Pause on blur", "button", "8")])
    assert waits(api.assistant_draft_issues("demo")) == {"button": (["2"], []), "blur": (["8"], ["button"])}
    with monkeypatch.context() as patch:
        patch.setattr(assistant_api.trackers.TRACKERS["github"], "can_depend", False)
        drafted = api.assistant_draft_issues("demo")
        assert waits(drafted) == {"button": ([], []), "blur": ([], [])} and drafted["open_issues"] == {}
        assert "- #2 Add a pause button" in api.asked            # still listed, so that it is not filed twice
        api.assistant_file_issues("demo", drafted["issues"])
        assert api.filed == [("Add a pause button", []), ("Pause on blur", [])]
    api.project["tracker"] = {"type": "trello"}
    assert waits(api.assistant_draft_issues("demo")) == {"button": ([], []), "blur": ([], [])}


def test_drafts_are_filed_dependencies_first_and_linked_to_the_issues_just_created(origin):
    # The model listed the dependent first; it also waits for an open issue, and names one that is not open.
    api = Batch(origin, [draft("blur", "Pause on blur", "button", "2", "999"), draft("sound", "Mute while paused", "blur"),
                         draft("button", "Add a pause button"), draft("docs", "Describe pausing")])
    drafted = api.assistant_draft_issues("demo")
    assert waits(drafted)["blur"] == (["2"], ["button"])
    result = api.assistant_file_issues("demo", drafted["issues"])
    assert api.filed == [("Add a pause button", []), ("Pause on blur", ["2", "21"]), ("Mute while paused", ["22"]), ("Describe pausing", [])]
    assert result["failed"] == []
    assert [(f["key"], f["item_id"], f["queued"], f["linked"]) for f in result["filed"]] == [
        ("button", "21", True, []), ("blur", "22", True, ["2", "21"]), ("sound", "23", True, ["22"]), ("docs", "24", True, [])]
    note, told = api.note()
    listed = "#21 Add a pause button; #22 Pause on blur; #23 Mute while paused; #24 Describe pausing"
    assert note == f"Filed from this conversation and handed to the agents: {listed}"
    assert told == f"(I filed these issues from our conversation; they are with the agents now, so don't file them again: {listed})"


def test_a_dependency_the_person_removed_or_on_a_draft_they_unticked_is_not_set(origin):
    api = Batch(origin, [draft("button", "Add a pause button", "8"), draft("blur", "Pause on blur", "button", "2"),
                         draft("sound", "Mute while paused", "blur", "button")])
    button, blur, sound = api.assistant_draft_issues("demo")["issues"]
    # The pause button is unticked: what waited for it is filed without that dependency, and keeps its others.
    result = api.assistant_file_issues("demo", [blur, sound], "", False)
    assert api.filed == [("Pause on blur", ["2"]), ("Mute while paused", ["21"])] and result["failed"] == []
    assert api.note()[0] == "Filed from this conversation and added to the backlog: #21 Pause on blur; #22 Mute while paused"
    # A dependency removed in the modal is not sent, so it is not set.
    api.filed.clear()
    api.assistant_file_issues("demo", [{**button, "depends_on": []}, {**blur, "depends_on_drafts": []}])
    assert api.filed == [("Add a pause button", []), ("Pause on blur", ["2"])]
    # What is sent is read as leniently as a draft is: ids as people write them, and nothing where there is no list.
    api.filed.clear()
    api.assistant_file_issues("demo", [{"title": "Pause on blur", "depends_on": ["#2", 8, " 2 ", ""], "depends_on_drafts": "button"},
                                       {"title": "Add a pause button", "body": "x", "kind": "task", "depends_on": None}])
    assert api.filed == [("Pause on blur", ["2", "8"]), ("Add a pause button", [])]


def test_a_draft_that_waits_for_one_that_could_not_be_filed_is_not_filed_and_both_can_be_tried_again(origin):
    api = Batch(origin, [draft("sound", "Mute while paused", "blur"), draft("blur", "Pause on blur", "button"),
                         draft("button", "Add a pause button", "2"), draft("docs", "Describe pausing")])
    drafted = api.assistant_draft_issues("demo")
    api.refuse = {"Add a pause button"}
    result = api.assistant_file_issues("demo", drafted["issues"])
    assert api.filed == [("Describe pausing", [])] and [f["key"] for f in result["filed"]] == ["docs"]
    assert result["failed"] == [
        {"key": "button", "title": "Add a pause button", "error": "GitHub said no"},
        {"key": "blur", "title": "Pause on blur", "error": 'Not filed, because it waits for "Add a pause button", which could not be filed.'},
        {"key": "sound", "title": "Mute while paused", "error": 'Not filed, because it waits for "Pause on blur", which could not be filed.'}]
    assert api.note()[0] == "Filed from this conversation and handed to the agents: #21 Describe pausing"

    # "Try the rest again" sends what failed, as it was: now they are filed in order.
    api.refuse = set()
    again = [d for d in drafted["issues"] if d["key"] in {f["key"] for f in result["failed"]}]
    result = api.assistant_file_issues("demo", again)
    assert api.filed[1:] == [("Add a pause button", ["2"]), ("Pause on blur", ["22"]), ("Mute while paused", ["23"])]
    assert result["failed"] == []

    # When nothing could be filed, nothing is noted in the chat.
    api.refuse, before = {"Add a pause button"}, api.note()
    result = api.assistant_file_issues("demo", again[1:])
    assert result["filed"] == [] and [f["key"] for f in result["failed"]] == ["button", "blur"] and api.note() == before


def test_a_filed_draft_whose_link_could_not_be_set_is_reported_as_not_handed_over(origin):
    api = Batch(origin, [draft("button", "Add a pause button"), draft("blur", "Pause on blur", "button", "2"),
                         draft("sound", "Mute while paused", "blur")])
    drafted = api.assistant_draft_issues("demo")
    api.made = {"Pause on blur": {"queued": False, "linked": ["2"], "unlinked": [{"id": "21", "reason": "GitHub said no"}]}}
    result = api.assistant_file_issues("demo", drafted["issues"])
    # It is filed, so what waits for it is filed too and linked to it.
    assert api.filed == [("Add a pause button", []), ("Pause on blur", ["2", "21"]), ("Mute while paused", ["22"])]
    assert result["failed"] == [] and [(f["item_id"], f["queued"]) for f in result["filed"]] == [("21", True), ("22", False), ("23", True)]
    assert result["filed"][1] == {"key": "blur", "item_id": "22", "title": "Pause on blur", "url": "", "queued": False, "linked": ["2"],
                                  "unlinked": [{"id": "21", "reason": "GitHub said no"}], "refused": ""}
    why = "#22 Pause on blur, because it could not be linked in the tracker to wait for #21 (GitHub said no)"
    note, told = api.note()
    assert note == ("Filed from this conversation and handed to the agents: #21 Add a pause button; #23 Mute while paused. "
                    f"Filed but not handed to the agents: {why}. "
                    "Each can be handed over from the board's Backlog column, once what it waits for is linked in the tracker.")
    assert "so don't file them again: #21 Add a pause button; #23 Mute while paused. " in told
    assert f"they were not handed to the agents and no agent is working on them, so don't file them again: {why})" in told

    # The same when the links were set and the tracker refused the label that hands it over.
    api.made = {"Add a pause button": {"queued": False, "refused": "the label does not exist"}}
    api.assistant_file_issues("demo", drafted["issues"][:1])
    assert api.note()[0] == ("Filed from this conversation, but not handed to the agents: #24 Add a pause button, because the tracker "
                             "refused the label that hands it over (the label does not exist). Each can be handed over from the "
                             "board's Backlog column, once what it waits for is linked in the tracker.")

    # Filed to the backlog only, nothing was to be handed over: the note still says which link is missing.
    api.made = {"Pause on blur": {"linked": [], "unlinked": [{"id": "2", "reason": ""}]}}
    api.assistant_file_issues("demo", [{**drafted["issues"][1], "depends_on_drafts": []}], "", False)
    assert api.note()[0] == ("Filed from this conversation and added to the backlog: #25 Pause on blur. #25 could not be linked in the "
                             "tracker to wait for #2 (the tracker gave no reason). Link the issues in the tracker before you hand it "
                             "over, or it will not wait.")


class SlowBedrock:
    """A model that announces a tool call and then says nothing for a long time, the way
    Bedrock does while a long tool input is being composed."""

    def __init__(self, release):
        self.release = release

    def converse_stream(self, **kwargs):
        release = self.release

        class Stream:
            """Like botocore's: closing it waits for whoever is in the middle of a read."""
            def __iter__(self):
                return stream()

            def close(self):
                release.wait(30)

        def stream():
            yield {"contentBlockStart": {"start": {"toolUse": {"toolUseId": "t1", "name": "create_issue"}}}}
            self.release.wait(30)
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": '{"title": "a", "body": "x"}'}}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "tool_use"}}
        return {"stream": Stream()}


class RealStreamApi(Api):
    _assistant_converse = AssistantApi._assistant_converse


def test_stop_interrupts_a_model_that_has_gone_quiet(origin, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(assistant_api.boto3, "client", lambda *a, **k: SlowBedrock(release))
    api = RealStreamApi(origin, [])
    try:
        api.assistant_send("demo", "rewrite everything")
        chat = api._assistant_chat("demo")
        deadline = time.time() + 5
        while time.time() < deadline and not any(e["type"] == "tool" for e in chat.events):
            time.sleep(0.02)
        assert [e["state"] for e in chat.events if e["type"] == "tool"] == ["running"]   # shown before the call has arrived

        started = time.time()
        api.assistant_stop("demo")
        while chat.running and time.time() - started < 5:
            time.sleep(0.02)
        assert not chat.running and time.time() - started < 1.5
        assert [e["state"] for e in chat.events if e["type"] == "tool"] == ["stopped"]
        assert chat.events[-1]["text"] == "Stopped."
        assert all("toolUse" not in b for m in chat.messages for b in m["content"])     # history is still sendable
    finally:
        release.set()


def test_a_cut_off_tool_call_is_reported_instead_of_run(origin):
    cut_off = {"toolUse": {"toolUseId": "t-cut", "name": "create_issue", "input": {"_truncated": True}}}
    api = Api(origin, [[cut_off]] * 6)
    api.assistant_send("demo", "write a very long file")
    events = finish(api)
    assert "cut off" in results(api)[0]["content"][0]["text"] and results(api)[0]["status"] == "error"
    # The same failure over and over ends the turn instead of running to the step limit.
    assert len([e for e in events if e["type"] == "tool"]) == assistant_api.MAX_FAILED_ROUNDS
    assert events[-1]["type"] == "note" and "all failed" in events[-1]["text"]


def test_a_conversation_is_turned_into_issues_the_person_checks_before_filing(origin):
    api = Api(origin, [[{"text": "The board needs a dark theme and the score should persist."}]])
    asked, filed = [], []

    def complete(model_id, system, messages, tools, tool_name, max_tokens=2000):
        asked.append((system, messages[0]["content"][0]["text"], tool_name))
        return {"issues": [{"title": "Add a  dark theme", "body": "Follow the system setting.", "kind": "task"},
                           {"title": "Persist the score", "body": "Keep it across reloads.", "kind": "prd"},
                           {"title": " ", "body": "no title"}]}
    api._assistant_complete = complete

    def create(project_id, title, body, prd, queue, depends_on=None):
        if "score" in title:
            raise RuntimeError("GitHub said no")
        filed.append((project_id, title, body, prd, queue, depends_on))
        return {"item_id": "12", "url": "https://github.com/acme/demo/issues/12"}
    api.factory_create_issue = create

    with pytest.raises(ValueError, match="no conversation"):
        api.assistant_draft_issues("demo")
    api.assistant_send("demo", "I want a dark theme, and keep my score between games.")
    finish(api)

    drafted = api.assistant_draft_issues("demo")
    assert [(d["title"], d["kind"]) for d in drafted["issues"]] == [("Add a dark theme", "task"), ("Persist the score", "prd")]
    system, transcript, tool = asked[0]
    assert tool == "draft_issues" and "Tetris" in system                      # the board, so nothing is filed twice
    assert "Person: I want a dark theme" in transcript and "Assistant: The board needs a dark theme" in transcript
    assert filed == []                                                        # drafting files nothing

    with pytest.raises(ValueError, match="at least one"):
        api.assistant_file_issues("demo", [])
    result = api.assistant_file_issues("demo", drafted["issues"])
    assert filed == [("demo", "Add a dark theme", "Follow the system setting.", False, True, [])]     # it waits for nothing
    assert [f["item_id"] for f in result["filed"]] == ["12"]
    assert result["failed"] == [{"key": drafted["issues"][1]["key"], "title": "Persist the score", "error": "GitHub said no"}]
    # The chat records it, and the assistant is told, so it doesn't file the same work again.
    events = api.assistant_poll("demo")["events"]
    assert events[-1]["type"] == "note" and "#12 Add a dark theme" in events[-1]["text"]
    chat = api._assistant_chat("demo")
    assert "don't file them again: #12 Add a dark theme" in chat.messages[-1]["content"][-1]["text"]

    # They can also be filed without handing them to the agents.
    api.assistant_file_issues("demo", drafted["issues"][:1], "", False)
    assert filed[-1] == ("demo", "Add a dark theme", "Follow the system setting.", False, False, [])
    assert "added to the backlog" in api.assistant_poll("demo")["events"][-1]["text"]
    assert "in the backlog, not yet with the agents" in chat.messages[-1]["content"][-1]["text"]


def test_project_settings_shows_what_is_stored_without_asking(origin, table):
    table.put_project({"id": "demo", "repo_url": "https://github.com/acme/demo", "max_tokens": 4_000_000,
                       "tracker": {"type": "jira", "token": "s3cret", "site": "acme"}}, new=True)
    table.set_default_model("us.anthropic.claude-sonnet-5")
    api = Api(origin, [[use("project_settings")], [{"text": "Still 4,000,000."}]])
    api._assistant_project = lambda project_id: table.get_project(project_id)
    api.assistant_send("demo", "did my token budget save?")
    events = finish(api)

    text = results(api)[0]["content"][0]["text"]
    assert '"max_tokens": 4000000' in text and "Last saved: 20" in text and "Created: 20" in text
    assert '"max_agents"' in text.split("Not stored")[1]                      # a default, labelled as one
    assert '"cache_dependencies": true' in text.split("Not stored")[1].split("Model in effect")[0]
    assert "us.anthropic.claude-sonnet-5 (the factory's default)" in text
    assert "s3cret" not in text and '"token": "(hidden)"' in text and '"site": "acme"' in text
    assert [e["state"] for e in events if e["type"] == "tool"] == ["done"]    # read-only: no approval card


PAGE = """<!doctype html><title>Settings</title>
<div id="view"><form id="settings"><input name="id" value="demo" disabled><input name="max_tokens" value="4000000">
<button type="submit">Save</button></form></div>
<script>
  // The bug this tool exists to catch: a field named "id" shadows the form's own id, so the handler never matches.
  document.getElementById("view").addEventListener("submit", (e) => {
    if (e.target.CHECK) { e.preventDefault(); console.log("saved", e.target.elements.max_tokens.value); }
  });
</script>"""
CLICK_SAVE = """const form = $("#settings"); form.elements.max_tokens.value = "10000000";
$("button", form).click(); await sleep(400); return {shown: $("#settings").elements.max_tokens.value};"""


@pytest.fixture
def page(tmp_path):
    """A local web server for one page; `serve(html)` returns its URL."""
    import functools
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    try:
        assistant_api.browser.find_browser()
    except RuntimeError:
        pytest.skip("no Chrome-family browser installed")
    site = tmp_path / "site"
    site.mkdir()
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(site))
    handler.log_message = lambda *a, **k: None
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def serve(html):
        (site / "index.html").write_text(html)
        return f"http://127.0.0.1:{server.server_address[1]}/"
    yield serve
    server.shutdown()


def test_check_page_sees_a_save_that_reloads_the_page(origin, page):
    broken = page(PAGE.replace("e.target.CHECK", 'e.target.id === "settings"'))
    api = Api(origin, [
        [use("check_page", url=broken, script=CLICK_SAVE)],
        [use("check_page", url="https://example.com/", script="return 1")],
        [{"text": "The save reloads the page."}],
    ])
    api.assistant_send("demo", "saving reverts my change")
    deadline = time.time() + 20
    while not (waiting := [e for e in api.assistant_poll("demo")["events"] if e["type"] == "tool" and e["state"] == "pending"]):
        assert time.time() < deadline, "the page check never asked for approval"
        time.sleep(0.02)
    assert waiting[0]["ask"]["heading"] == broken and waiting[0]["ask"]["code"] == CLICK_SAVE   # the person sees the script first
    api.assistant_approve("demo", waiting[0]["id"], "once")
    finish(api, timeout=90)

    report, remote = results(api)
    text = report["content"][0]["text"]
    assert "navigated 1 time(s) after it first loaded" in text and "?max_tokens=10000000" in text
    assert "ended the script" in text and "[log] saved" not in text
    assert remote["status"] == "error" and "served from this Mac" in remote["content"][0]["text"]


def test_check_page_reports_the_result_console_and_errors(page):
    url = page(PAGE.replace("e.target.CHECK", 'e.target.matches("#settings")') + "<script>setTimeout(() => missing(), 0)</script>")
    text = assistant_api.browser.check_page(url, CLICK_SAVE, wait_seconds=0.3)
    assert 'The script returned:\n{"shown": "10000000"}' in text and "[log] saved 10000000" in text
    assert "navigated" not in text.split("Navigations")[0]                    # it stayed on the page
    assert "ReferenceError: missing is not defined" in text
    assert "The script threw: Error: no button" in assistant_api.browser.check_page(url, 'throw new Error("no button")', wait_seconds=0)
    with pytest.raises(RuntimeError, match="Nothing is listening"):
        assistant_api.browser.check_page("http://127.0.0.1:9/")


PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
PNG = base64.b64decode(PNG_BASE64)
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32


def shot(data=PNG, name="board.png"):
    """A screenshot the way the UI sends it."""
    return {"name": name, "data": base64.b64encode(data).decode()}


def images_sent(api):
    """The image blocks in the last model request, in order."""
    return [b["image"] for m in api.sent[-1][2] for b in m["content"] if "image" in b]


def test_a_screenshot_reaches_the_model_with_the_text(origin):
    api = Api(origin, [[{"text": "The Done column is empty."}], [{"text": "Yes."}]])
    update = api.assistant_send("demo", "what is wrong with this column?",
                                images=[{"name": "board.png", "data": f"data:image/png;base64,{PNG_BASE64}"}])
    finish(api)
    assert api.sent[-1][2] == [{"role": "user", "content": [{"image": {"format": "png", "source": {"bytes": PNG}}},
                                                            {"text": "what is wrong with this column?"}]}]

    # The chat shows that it is attached, and can draw it.
    user = update["events"][0]
    assert user["type"] == "user" and user["text"] == "what is wrong with this column?"
    assert [i["name"] for i in user["images"]] == ["board.png"]
    assert api.assistant_image("demo", user["images"][0]["id"]) == f"data:image/png;base64,{PNG_BASE64}"
    with pytest.raises(ValueError):
        api.assistant_image("demo", "../demo.json")

    # A message without one is the same as ever, and the screenshot stays part of the conversation.
    update = api.assistant_send("demo", "is that a bug?")
    finish(api)
    assert "images" not in [e for e in update["events"] if e["type"] == "user"][-1]
    assert api.sent[-1][2][-1] == {"role": "user", "content": [{"text": "is that a bug?"}]}
    assert images_sent(api) == [{"format": "png", "source": {"bytes": PNG}}]

    # Saved, the conversation holds the name of the image file rather than its bytes, and it survives a restart.
    chat = api._assistant_chat("demo")
    assert PNG_BASE64 not in chat.path.read_text() and json.loads(chat.path.read_text())["events"][0]["images"] == user["images"]
    assert [f.read_bytes() for f in chat.images.iterdir()] == [PNG]
    AssistantApi._assistant_chats.clear()
    api.script = [[{"text": "Still there."}]]
    api.assistant_send("demo", "and now?")
    finish(api)
    assert images_sent(api) == [{"format": "png", "source": {"bytes": PNG}}]
    assert api.assistant_open("demo")["events"][0]["images"] == user["images"]

    # A new chat takes the screenshots with it.
    api.assistant_reset("demo")
    assert not chat.images.exists() and api.assistant_open("demo")["events"] == []


class RecordingBedrock:
    """Answers in one piece of text and keeps the request it was given."""

    def __init__(self):
        self.requests = []

    def converse_stream(self, **kwargs):
        self.requests.append(kwargs)
        return {"stream": iter([{"contentBlockDelta": {"delta": {"text": "A red header."}}}, {"contentBlockStop": {}},
                                {"messageStop": {"stopReason": "end_turn"}}])}


def test_the_bedrock_request_carries_the_image(origin, monkeypatch):
    bedrock = RecordingBedrock()
    monkeypatch.setattr(assistant_api.boto3, "client", lambda *a, **k: bedrock)
    api = RealStreamApi(origin, [])
    api.assistant_send("demo", "what colour is the header?", images=[shot(JPEG, "header.jpg")])
    events = finish(api)
    assert bedrock.requests[0]["messages"] == [{"role": "user", "content": [
        {"image": {"format": "jpeg", "source": {"bytes": JPEG}}}, {"text": "what colour is the header?"}, assistant_api.CACHE_POINT]}]
    assert events[-1]["text"] == "A red header."


def test_screenshots_are_checked_before_anything_is_sent(origin):
    api = Api(origin, [[{"text": "A board."}]])
    for images, complaint in [
        ([shot(b"<html>not an image</html>", "page.html")], "page.html isn't a PNG, JPEG, GIF or WebP image"),
        ([{"name": "broken.png", "data": "not base64!"}], "broken.png couldn't be read"),
        ([shot(PNG + b"\x00" * assistant_api.MAX_IMAGE_BYTES, "huge.png")], "huge.png is too large"),
        ([shot()] * (assistant_api.MAX_IMAGES + 1), f"at most {assistant_api.MAX_IMAGES} screenshots"),
    ]:
        with pytest.raises(ValueError, match=complaint):
            api.assistant_send("demo", "look", images=images)
    with pytest.raises(ValueError, match="Type a message first"):
        api.assistant_send("demo", " ", images=[])
    chat = api._assistant_chat("demo")
    assert chat.events == [] and chat.messages == [] and not chat.images.exists() and not chat.running

    # Several at once, and no words, are both fine. The format comes from the bytes, not the name.
    update = api.assistant_send("demo", "", images=[shot(PNG, "one.png"), shot(JPEG, "two.png")])
    finish(api)
    assert [i["name"] for i in update["events"][0]["images"]] == ["one.png", "two.png"]
    assert api.sent[-1][2][0]["content"] == [{"image": {"format": "png", "source": {"bytes": PNG}}},
                                             {"image": {"format": "jpeg", "source": {"bytes": JPEG}}}]


def test_only_the_newest_screenshots_are_sent(origin, monkeypatch):
    monkeypatch.setattr(assistant_api, "MAX_HISTORY_IMAGES", 2)
    api = Api(origin, [[{"text": "OK."}]] * 2)
    api.assistant_send("demo", "first", images=[shot(PNG), shot(JPEG)])
    finish(api)
    api.assistant_send("demo", "second", images=[shot(JPEG)])
    finish(api)
    first, _, second = api.sent[-1][2]
    assert first["content"] == [{"text": assistant_api.IMAGE_GONE}, {"image": {"format": "jpeg", "source": {"bytes": JPEG}}}, {"text": "first"}]
    assert second["content"] == [{"image": {"format": "jpeg", "source": {"bytes": JPEG}}}, {"text": "second"}]
    # One whose file has gone missing is left out the same way, instead of failing the message.
    chat = api._assistant_chat("demo")
    for file in chat.images.iterdir():
        file.unlink()
    assert [b for m in chat.outgoing() for b in m["content"] if "image" in b] == []


def test_a_refused_screenshot_does_not_block_the_next_message(origin):
    api = Api(origin, [])

    def refuse(*args, **kwargs):
        raise ClientError({"Error": {"Code": "ValidationException", "Message": "This model doesn't support images."}}, "ConverseStream")
    api._assistant_converse = refuse
    api.assistant_send("demo", "what is this?", images=[shot()])
    events = finish(api)
    assert [e["type"] for e in events] == ["user", "error", "note"] and "left out" in events[-1]["text"]
    assert events[0]["images"]      # still shown on the message it was sent with

    del api._assistant_converse
    api.script = [[{"text": "Hi."}]]
    api.assistant_send("demo", "never mind, hello")
    finish(api)
    assert api.sent[-1][2] == [{"role": "user", "content": [
        {"text": assistant_api.IMAGE_GONE}, {"text": "what is this?"}, {"text": "never mind, hello"}]}]


# ---- prompt caching ---------------------------------------------------------

class CachingBedrock:
    """A scripted model behind the real request: keeps every request as it was sent, and reports token usage the
    way Bedrock does with caching on. With `takes_cache_points=False` it refuses a request that has one."""

    def __init__(self, script, takes_cache_points=True, usage=None):
        self.script, self.takes_cache_points, self.requests = list(script), takes_cache_points, []
        self.usage = usage or {"inputTokens": 4, "outputTokens": 10, "cacheReadInputTokens": 900, "cacheWriteInputTokens": 30}

    def converse_stream(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))                # a copy: what was sent, whatever happens to it later
        if not self.takes_cache_points and cache_points(kwargs):
            raise ClientError({"Error": {"Code": "ValidationException", "Message": "This model does not take cache points."}},
                              "ConverseStream")
        events = []
        for block in self.script.pop(0):
            if "toolUse" in block:
                call = block["toolUse"]
                events += [{"contentBlockStart": {"start": {"toolUse": {"toolUseId": call["toolUseId"], "name": call["name"]}}}},
                           {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(call["input"])}}}}]
            else:
                events.append({"contentBlockDelta": {"delta": {"text": block["text"]}}})
            events.append({"contentBlockStop": {}})
        reason = "tool_use" if any("toolUse" in e.get("contentBlockStart", {}).get("start", {}) for e in events) else "end_turn"
        return {"stream": iter([*events, {"messageStop": {"stopReason": reason}}, {"metadata": {"usage": self.usage}}])}


def cache_points(request):
    """Where a request has cache points: the index of each in the tools, the system prompt and each message."""
    def at(blocks):
        return [n for n, block in enumerate(blocks) if "cachePoint" in block]
    found = {"tools": at(request["toolConfig"]["tools"]), "system": at(request["system"]),
             "messages": [(m, n) for m, message in enumerate(request["messages"]) for n in at(message["content"])]}
    return {where: points for where, points in found.items() if points}


def test_the_assistant_is_told_that_a_question_ends_the_reply_with_no_steps_after_it():
    told = " ".join(assistant_api.SYSTEM.split())
    # The person cannot answer while it works, and a question above its steps is missed: asking is the last thing it does.
    assert "The person cannot reply while you are working" in told
    assert "never write a question before tool calls in the same reply" in told
    assert "ask and end the reply there, calling no tool after asking" in told
    # Work that does not need the answer goes on, on an assumption it names, and the question comes at the very end.
    assert "say what you assume, do the work, and put any question still open at the end of your final reply" in told
    assert "(factory_items, factory_item, project_settings) may come first" in told
    # A bug report follows the same rule: it is no longer told to ask and keep looking in the same turn.
    assert "If that is not clear and it decides where to look, ask and stop; otherwise go on." in told
    assert "while you start looking" not in told and "in your first reply" not in told
    # The text is sent as it is, never formatted.
    assert "{" not in assistant_api.SYSTEM and "}" not in assistant_api.SYSTEM


def test_the_chat_request_is_cached_up_to_the_tools_the_fixed_instructions_and_the_conversation(origin, monkeypatch):
    bedrock = CachingBedrock([[{"text": "Looking."}, use("factory_items")], [use("checkout", pull_request=7)],
                              [use("read_file", path="src/game.js")], [{"text": "It drops by `ROWS`."}]])
    monkeypatch.setattr(assistant_api.boto3, "client", lambda *a, **k: bedrock)
    api = RealStreamApi(origin, [])
    api.assistant_send("demo", "how does tetris drop pieces?")
    assert finish(api)[-1]["text"] == "It drops by `ROWS`."
    point = assistant_api.CACHE_POINT
    assert point == {"cachePoint": {"type": "default"}} and len(bedrock.requests) == 4

    for request in bedrock.requests:
        # One after the tools, one after the fixed instructions, one at the end of the conversation: three of Bedrock's four.
        tools, system, messages = request["toolConfig"]["tools"], request["system"], request["messages"]
        assert cache_points(request) == {"tools": [len(tools) - 1], "system": [1],
                                         "messages": [(len(messages) - 1, len(messages[-1]["content"]) - 1)]}
        assert tools[:-1] == assistant_api.TOOLS
        # The instructions come first and never change; what is true right now follows the cache point.
        assert [list(block) for block in system] == [["text"], ["cachePoint"], ["text"]]
        assert system[0]["text"] == assistant_api.SYSTEM and "{" not in assistant_api.SYSTEM
        assert system[2]["text"].startswith("\n\nProject: demo\nRepository: ") and "Local checkout: " in system[2]["text"]
    first, last = bedrock.requests[0], bedrock.requests[-1]
    # The checkout's state changed between the calls: the tools and the fixed text are the same bytes all the same.
    assert "nothing checked out yet" in first["system"][2]["text"] and "Add tetris" in last["system"][2]["text"]
    assert json.dumps([first["toolConfig"], first["system"][:2]]) == json.dumps([last["toolConfig"], last["system"][:2]])
    # Each call sends what the one before it sent and marked, unchanged, and then what is new.
    for earlier, later in zip(bedrock.requests, bedrock.requests[1:]):
        marked = [{**m, "content": [b for b in m["content"] if "cachePoint" not in b]} for m in earlier["messages"]]
        assert later["messages"][:len(marked)] == marked and len(later["messages"]) == len(marked) + 2

    # The cache points are in what is sent only: not in the conversation, in memory or on disk, or the next call would repeat them.
    chat = api._assistant_chat("demo")
    assert len(chat.messages) == 8 and "cachePoint" not in json.dumps(chat.messages) + chat.path.read_text()
    assert "cachePoint" not in json.dumps(chat.outgoing())
    bedrock.script = [[{"text": "Yes."}]]
    api.assistant_send("demo", "sure?")
    finish(api)
    assert cache_points(bedrock.requests[-1])["messages"] == [(8, 1)] and "cachePoint" not in json.dumps(chat.messages)


def test_the_instructions_are_the_same_bytes_when_only_the_items_status_changes(origin, monkeypatch):
    bedrock = CachingBedrock([[use("factory_items")], [{"text": "It is in review."}]])
    monkeypatch.setattr(assistant_api.boto3, "client", lambda *a, **k: bedrock)
    api = RealStreamApi(origin, [])
    status = iter(["RUNNING", "IN_REVIEW"])
    api.factory_item = lambda pid, item_id: {"item_id": item_id, "title": "Tetris", "kind": "task", "status": next(status),
                                             "branch": "factory/1-tetris", "pr_number": 7, "body": "Build it."}
    api.assistant_send("demo", "where is this?", "1")
    while api.assistant_poll("demo", 0, "1")["running"]:
        time.sleep(0.02)
    first, second = bedrock.requests
    assert first["system"][2] != second["system"][2] and "Pull request: #7" in second["system"][2]["text"]
    assert "about one work item" in first["system"][2]["text"] and first["system"][2]["text"].endswith("Description:\nBuild it.")
    assert first["system"][:2] == second["system"][:2] == [{"text": assistant_api.SYSTEM}, assistant_api.CACHE_POINT]
    assert first["toolConfig"] == second["toolConfig"]
    # The model is told what it was told before the split, the instructions now ahead of the facts.
    told = "".join(block.get("text", "") for block in second["system"])
    assert told.startswith("You are the assistant inside AWS Software Factory")
    assert told.index("Your tools:\n- factory_items") < told.index("How to work:") < told.index("Keep answers short and concrete.")
    assert told.index("put commands and paths in backticks.\n\nProject: demo\n") < told.index("Local checkout: ") < told.index("Status: ")


def test_a_model_that_refuses_cache_points_is_asked_again_without_them(origin, monkeypatch):
    bedrock = CachingBedrock([[use("factory_items")], [{"text": "One item."}]], takes_cache_points=False,
                             usage={"inputTokens": 500, "outputTokens": 20})
    monkeypatch.setattr(assistant_api.boto3, "client", lambda *a, **k: bedrock)
    api = RealStreamApi(origin, [])
    api.settings["model_id"] = "anthropic.claude-old"
    api.assistant_send("demo", "what is on the board?")
    events = finish(api)
    assert [e["type"] for e in events] == ["user", "tool", "text"] and events[-1]["text"] == "One item."     # no error reached the chat
    # The first call was refused and sent again without cache points; the second call had none to begin with.
    assert [bool(cache_points(r)) for r in bedrock.requests] == [True, False, False]
    refused, retried = bedrock.requests[:2]
    assert retried["messages"] == [{"role": "user", "content": [{"text": "what is on the board?"}]}]
    assert retried["toolConfig"]["tools"] == assistant_api.TOOLS == refused["toolConfig"]["tools"][:-1]
    assert [b["text"] for b in retried["system"]] == [b["text"] for b in refused["system"] if "text" in b]     # told the same
    assert AssistantApi._assistant_uncached == {"anthropic.claude-old"}
    assert api.assistant_poll("demo")["usage"] == {"input_tokens": 1000, "output_tokens": 40, "cache_read_tokens": 0, "cache_write_tokens": 0}

    # Another model is still sent them, and a failure that is not about caching is not retried into a success.
    api.settings["model_id"] = "anthropic.claude-new"
    bedrock.script, bedrock.takes_cache_points = [[{"text": "Still one."}]], True
    api.assistant_send("demo", "and now?")
    finish(api)
    assert list(cache_points(bedrock.requests[-1])) == ["tools", "system", "messages"]

    def invalid(**kwargs):
        bedrock.requests.append(kwargs)
        raise ClientError({"Error": {"Code": "ValidationException", "Message": "The input is too long."}}, "ConverseStream")
    bedrock.converse_stream, before = invalid, len(bedrock.requests)
    api.assistant_send("demo", "and now?")
    assert finish(api)[-1]["type"] == "error" and "The input is too long." in finish(api)[-1]["text"]
    assert len(bedrock.requests) == before + 2 and AssistantApi._assistant_uncached == {"anthropic.claude-old"}


def test_the_chat_keeps_count_of_its_tokens_and_what_the_cache_did(origin, monkeypatch):
    bedrock = CachingBedrock([[use("factory_items")], [{"text": "One item."}]])
    monkeypatch.setattr(assistant_api.boto3, "client", lambda *a, **k: bedrock)
    api = RealStreamApi(origin, [])
    assert api.assistant_open("demo")["usage"] == {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
    api.assistant_send("demo", "what is on the board?")
    finish(api)
    # Two calls, each reported as {4 new, 900 read, 30 written, 10 out}. Input is all three: the cache counts are a part of it.
    counted = {"input_tokens": 1868, "output_tokens": 20, "cache_read_tokens": 1800, "cache_write_tokens": 60}
    assert api.assistant_poll("demo")["usage"] == counted == api.assistant_open("demo")["usage"]
    assert api._assistant_chat("demo").usage == counted

    # The count stays with the conversation over a restart, and a new chat starts from nothing.
    AssistantApi._assistant_chats.clear()
    assert api.assistant_open("demo")["usage"] == counted
    bedrock.script, bedrock.usage = [[{"text": "Yes."}]], {"inputTokens": 100, "outputTokens": 5}     # a call with caching off
    api.assistant_send("demo", "sure?")
    finish(api)
    assert api.assistant_poll("demo")["usage"] == {"input_tokens": 1968, "output_tokens": 25, "cache_read_tokens": 1800, "cache_write_tokens": 60}
    api.assistant_reset("demo")
    assert api.assistant_open("demo")["usage"] == {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}


# ---- a model of another provider (an OpenAI GPT model served by Bedrock) --------
#
# The streams, the refusals' wording and the usage reports below are what Bedrock sent for
# us.openai.gpt-6.2-sol and openai.gpt-oss-120b-1:0 (measured in us-east-1), shortened.

GPT = "us.openai.gpt-6.2-sol"
CLAUDE = "us.anthropic.claude-sonnet-5"
NO_CACHE_POINTS = "This model doesn't support the cachePoint field. Remove cachePoint and try again."
NO_IMAGES = "This model doesn't support the image content block that you provided. Update the content block and try again."
CHAT_SYSTEM = assistant_api.SYSTEM + "\n\nProject: demo\nLocal checkout: nothing checked out yet"


def refusal(message, code="ValidationException", operation="ConverseStream"):
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


def text_block(text, index=0):
    """A text block as it is streamed: a few words at a time, then the block's end. Text has no start event."""
    pieces = [word if n == 0 else " " + word for n, word in enumerate(text.split(" "))]
    return [*({"contentBlockDelta": {"delta": {"text": piece}, "contentBlockIndex": index}} for piece in pieces),
            {"contentBlockStop": {"contentBlockIndex": index}}]


def tool_block(tool_id, name, *fragments, index=1):
    """A tool call as it is streamed: its start, its input as JSON text in as many pieces as given, its end."""
    return [{"contentBlockStart": {"start": {"toolUse": {"toolUseId": tool_id, "name": name}}, "contentBlockIndex": index}},
            *({"contentBlockDelta": {"delta": {"toolUse": {"input": fragment}}, "contentBlockIndex": index}} for fragment in fragments),
            {"contentBlockStop": {"contentBlockIndex": index}}]


def reasoning_block(text, index, start=None):
    """A reasoning block. Bedrock streams it without a start event; `start` adds one, for a model that sends it."""
    return [*([{"contentBlockStart": {"start": start, "contentBlockIndex": index}}] if start is not None else []),
            *({"contentBlockDelta": {"delta": {"reasoningContent": {"text": piece}}, "contentBlockIndex": index}} for piece in text.split(". ")),
            {"contentBlockDelta": {"delta": {"reasoningContent": {"signature": "c2lnbmVk"}}, "contentBlockIndex": index}},
            {"contentBlockStop": {"contentBlockIndex": index}}]


def stream_end(reason, usage=None):
    return [{"messageStop": {"stopReason": reason}},
            {"metadata": {"usage": usage or {"inputTokens": 240, "outputTokens": 74, "totalTokens": 314}, "metrics": {"latencyMs": 631}}}]


class StreamedBedrock:
    """A model behind the real request that streams exactly the events it is given, one list for each call, and
    keeps every request as it was sent. `refuses` reads a request and says what is wrong with it, if anything."""

    def __init__(self, streams, refuses=None):
        self.streams, self.refuses, self.requests, self.clients = list(streams), refuses, [], []

    def client(self, *args, **kwargs):
        self.clients.append((args, kwargs))
        return self

    def converse_stream(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        problem = self.refuses(kwargs) if self.refuses else None
        if problem:
            raise refusal(problem)
        return {"stream": iter([{"messageStart": {"role": "assistant"}}, *self.streams.pop(0)])}


def no_cache_points(request):
    return NO_CACHE_POINTS if cache_points(request) else None


def converse(model_id, messages, system=CHAT_SYSTEM):
    """One call of the real _assistant_converse: the message, the stop reason, the text as it arrived, the tool
    calls as they were announced, and the usage that was reported."""
    pieces, announced, usage = [], [], []
    message, reason = RealStreamApi("", [])._assistant_converse(
        model_id, system, messages, pieces.append, lambda: False, on_tool=lambda tool_id, name: announced.append((tool_id, name)),
        on_usage=usage.append)
    return message, reason, pieces, announced, usage


def test_a_gpt_model_streams_text_calls_a_tool_and_answers_from_its_result(monkeypatch):
    first_usage = {"inputTokens": 2, "outputTokens": 35, "totalTokens": 2498, "cacheReadInputTokens": 0, "cacheWriteInputTokens": 2461}
    bedrock = StreamedBedrock([
        [*text_block("I’ll read the file."), *tool_block("call_8c2a7bd8", "read_file", '{"path": "src/game.js"}'), *stream_end("tool_use", first_usage)],
        [*text_block("It drops by `ROWS`."), *stream_end("end_turn")]], refuses=no_cache_points)
    monkeypatch.setattr(assistant_api.boto3, "client", bedrock.client)
    asked = [{"role": "user", "content": [{"text": "how does tetris drop pieces?"}]}]

    message, reason, pieces, announced, usage = converse(GPT, asked)
    assert pieces == ["I’ll", " read", " the", " file."]                       # shown as it arrives
    assert message == {"role": "assistant", "content": [
        {"text": "I’ll read the file."}, {"toolUse": {"toolUseId": "call_8c2a7bd8", "name": "read_file", "input": {"path": "src/game.js"}}}]}
    assert reason == "tool_use" and announced == [("call_8c2a7bd8", "read_file")] and usage == [first_usage]

    # The next turn sends the call back with its result, and the model answers from it.
    result = {"toolResult": {"toolUseId": "call_8c2a7bd8", "status": "success", "content": [{"text": "function drop() { return ROWS; }"}]}}
    conversation = [*asked, message, {"role": "user", "content": [result]}]
    answer, reason, pieces, announced, _ = converse(GPT, conversation)
    assert answer == {"role": "assistant", "content": [{"text": "It drops by `ROWS`."}]} and reason == "end_turn" and announced == []
    assert "".join(pieces) == "It drops by `ROWS`."
    # It refused the cache points once, before anything was shown, and was not sent them again.
    assert [bool(cache_points(r)) for r in bedrock.requests] == [True, False, False]
    assert bedrock.requests[-1] == {"modelId": GPT, "system": [{"text": assistant_api.SYSTEM}, {"text": CHAT_SYSTEM[len(assistant_api.SYSTEM):]}],
                                    "messages": conversation, "toolConfig": {"tools": assistant_api.TOOLS},
                                    "inferenceConfig": {"maxTokens": assistant_api.MAX_OUTPUT_TOKENS}}
    assert AssistantApi._assistant_uncached == {GPT}


def test_a_gpt_model_that_refuses_cache_points_is_asked_again_before_any_output_and_remembered(origin, monkeypatch):
    usage = iter([{"inputTokens": 2, "outputTokens": 35, "totalTokens": 2498, "cacheReadInputTokens": 0, "cacheWriteInputTokens": 2461},
                  {"inputTokens": 61, "outputTokens": 4, "totalTokens": 2535, "cacheReadInputTokens": 2470, "cacheWriteInputTokens": 0},
                  {"inputTokens": 30, "outputTokens": 3, "totalTokens": 33}])
    bedrock = StreamedBedrock([[*text_block("Looking."), *tool_block("call_1", "factory_items", "{}"), *stream_end("tool_use", next(usage))],
                               [*text_block("One item."), *stream_end("end_turn", next(usage))]], refuses=no_cache_points)
    monkeypatch.setattr(assistant_api.boto3, "client", bedrock.client)
    api = RealStreamApi(origin, [])
    api.settings["model_id"] = GPT
    api.assistant_send("demo", "what is on the board?")
    events = finish(api)
    # No error reached the chat, and nothing was shown twice: the refusal came before any of the answer.
    assert [(e["type"], e.get("text") or e.get("name")) for e in events] == [
        ("user", "what is on the board?"), ("text", "Looking."), ("tool", "factory_items"), ("text", "One item.")]
    assert [bool(cache_points(r)) for r in bedrock.requests] == [True, False, False]
    refused, retried = bedrock.requests[:2]
    assert retried["messages"] == [{"role": "user", "content": [{"text": "what is on the board?"}]}]
    assert retried["toolConfig"] == {"tools": assistant_api.TOOLS} and refused["toolConfig"]["tools"][:-1] == assistant_api.TOOLS
    assert [b["text"] for b in retried["system"]] == [b["text"] for b in refused["system"] if "text" in b]       # told the same
    assert AssistantApi._assistant_uncached == {GPT}
    # The model caches on its own account and says so: what it read and wrote is input, counted once.
    assert api.assistant_poll("demo")["usage"] == {"input_tokens": 2 + 2461 + 61 + 2470, "output_tokens": 39,
                                                   "cache_read_tokens": 2470, "cache_write_tokens": 2461}

    # Later calls send it no cache point: one request for one answer.
    bedrock.streams = [[*text_block("Still one."), *stream_end("end_turn", next(usage))]]
    api.assistant_send("demo", "and now?")
    assert finish(api)[-1]["text"] == "Still one."
    assert len(bedrock.requests) == 4 and not cache_points(bedrock.requests[-1])
    assert api.assistant_poll("demo")["usage"]["input_tokens"] == 2 + 2461 + 61 + 2470 + 30


class QuietAfterRefusal:
    """A model that refuses cache points and then goes quiet on the request without them: either before it
    answers at all (`quiet="before"`) or after announcing a tool call, as SlowBedrock does."""

    def __init__(self, release, quiet):
        self.release, self.quiet, self.requests = release, quiet, []

    def converse_stream(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        if cache_points(kwargs):
            raise refusal(NO_CACHE_POINTS)
        if self.quiet == "before":
            self.release.wait(30)
            return {"stream": iter([{"messageStart": {"role": "assistant"}}, *text_block("Too late."), *stream_end("end_turn")])}
        return SlowBedrock(self.release).converse_stream(**kwargs)


@pytest.mark.parametrize("quiet", ["before", "during"])
def test_stop_works_while_a_request_is_asked_again_without_cache_points(origin, monkeypatch, quiet):
    release = threading.Event()
    bedrock = QuietAfterRefusal(release, quiet)
    monkeypatch.setattr(assistant_api.boto3, "client", lambda *a, **k: bedrock)
    api = RealStreamApi(origin, [])
    api.settings["model_id"] = GPT
    try:
        api.assistant_send("demo", "rewrite everything")
        chat = api._assistant_chat("demo")
        deadline = time.time() + 5
        while time.time() < deadline and (len(bedrock.requests) < 2 or (quiet == "during" and not any(e["type"] == "tool" for e in chat.events))):
            time.sleep(0.02)
        assert [bool(cache_points(r)) for r in bedrock.requests] == [True, False]       # the second request is the one in flight

        started = time.time()
        api.assistant_stop("demo")
        while chat.running and time.time() - started < 5:
            time.sleep(0.02)
        assert not chat.running and time.time() - started < 1.5
        assert [e["type"] for e in chat.events] == ["user", *(["tool"] if quiet == "during" else []), "note"]
        assert chat.events[-1]["text"] == "Stopped." and [e["state"] for e in chat.events if e["type"] == "tool"] == ["stopped"] * (quiet == "during")
        assert chat.messages == [{"role": "user", "content": [{"text": "rewrite everything"}]}]       # still sendable
    finally:
        release.set()


def test_a_reasoning_block_in_the_stream_changes_nothing_about_the_message(monkeypatch):
    text, call = "Looking at the file.", ("call_2", "read_file", '{"path": "src/', 'game.js"}')
    said, end = text_block(text), stream_end("tool_use")
    plain = [*said, *tool_block(*call), *end]
    streams = {
        "between the text and the tool call": [
            *said, *reasoning_block("The user asks how pieces drop. Read the file", 1), *tool_block(*call, index=2), *end],
        "with a start event of its own": [*said, *reasoning_block("Read the file", 1, start={}), *tool_block(*call, index=2), *end],
        "with a start event that names it": [
            *said, *reasoning_block("Read the file", 1, start={"reasoningContent": {}}), *tool_block(*call, index=2), *end],
        # As openai.gpt-oss-120b streams: an empty piece of text first, then its reasoning, then what it says and does.
        "ahead of everything": [*text_block("", 0), *reasoning_block("Read the file", 1), *text_block(text, 2), *tool_block(*call, index=3), *end],
        "redacted, and after the tool call too": [
            *said, {"contentBlockDelta": {"delta": {"reasoningContent": {"redactedContent": b"\x00\x01"}}, "contentBlockIndex": 1}},
            {"contentBlockStop": {"contentBlockIndex": 1}}, *tool_block(*call, index=2), *reasoning_block("Done", 3), *end],
    }
    bedrock = StreamedBedrock([plain, *streams.values()])
    monkeypatch.setattr(assistant_api.boto3, "client", bedrock.client)
    asked = [{"role": "user", "content": [{"text": "how does tetris drop pieces?"}]}]
    expected = converse(GPT, asked)
    assert expected[0] == {"role": "assistant", "content": [
        {"text": text}, {"toolUse": {"toolUseId": "call_2", "name": "read_file", "input": {"path": "src/game.js"}}}]}
    assert expected[1:4] == ("tool_use", ["Looking", " at", " the", " file."], [("call_2", "read_file")])
    for where in streams:
        assert converse(GPT, asked) == expected, where       # the message, the stop reason, what was shown, the usage

    # An answer that is reasoning and nothing else is an empty message, which the chat does not keep.
    bedrock.streams = [[*reasoning_block("Nothing to add", 0), *stream_end("end_turn")]]
    assert converse(GPT, asked)[:3] == ({"role": "assistant", "content": []}, "end_turn", [])


@pytest.mark.parametrize("fragments, parsed", [
    (['{"path": "src/game.js", "start_line": 1}'], {"path": "src/game.js", "start_line": 1}),                     # in one piece
    (['{"pa', 'th": "src/', 'game.js", "start', '_line": 1}'], {"path": "src/game.js", "start_line": 1}),          # as it is written
    (["", '{"path": "src/game.js", ', '"start_line": 1}', ""], {"path": "src/game.js", "start_line": 1}),
    (["{}"], {}), ([""], {}), ([], {}),                                                                            # a call without arguments
    (['{"path": "src/ga'], {"_truncated": True}),                                                                  # cut off by the output limit
])
def test_tool_input_parses_whether_it_arrives_whole_or_in_fragments(monkeypatch, fragments, parsed):
    bedrock = StreamedBedrock([[*text_block("Reading."), *tool_block("call_3", "read_file", *fragments), *tool_block("call_4", "factory_items", index=2),
                                *stream_end("tool_use")]])
    monkeypatch.setattr(assistant_api.boto3, "client", bedrock.client)
    message, reason, _, announced, _ = converse(GPT, [{"role": "user", "content": [{"text": "read it"}]}])
    assert message["content"] == [{"text": "Reading."}, {"toolUse": {"toolUseId": "call_3", "name": "read_file", "input": parsed}},
                                  {"toolUse": {"toolUseId": "call_4", "name": "factory_items", "input": {}}}]
    assert reason == "tool_use" and announced == [("call_3", "read_file"), ("call_4", "factory_items")]


def test_a_screenshot_is_sent_to_a_gpt_model_as_to_any_other_and_a_refusal_is_explained(origin, monkeypatch):
    bedrock = StreamedBedrock([[*text_block("A red header."), *stream_end("end_turn")]], refuses=no_cache_points)
    monkeypatch.setattr(assistant_api.boto3, "client", bedrock.client)
    api = RealStreamApi(origin, [])
    api.settings["model_id"] = GPT
    api.assistant_send("demo", "what colour is the header?", images=[shot(JPEG, "header.jpg")])
    assert finish(api)[-1]["text"] == "A red header."
    image = {"image": {"format": "jpeg", "source": {"bytes": JPEG}}}
    assert bedrock.requests[0]["messages"] == [{"role": "user", "content": [image, {"text": "what colour is the header?"}, assistant_api.CACHE_POINT]}]
    assert bedrock.requests[1]["messages"] == [{"role": "user", "content": [image, {"text": "what colour is the header?"}]}]

    # A model that takes no images (openai.gpt-oss-120b-1:0 answers like this) refuses the request with or without
    # cache points. The person is told, the screenshots leave the conversation, and the model is not taken for one
    # that refuses cache points.
    api.settings["model_id"] = "openai.gpt-oss-120b-1:0"
    bedrock.refuses, before = lambda request: NO_IMAGES, len(bedrock.requests)
    api.assistant_send("demo", "and this one?", images=[shot()])
    events = finish(api)
    assert [e["type"] for e in events[-3:]] == ["user", "error", "note"] and NO_IMAGES in events[-2]["text"]
    assert "not every model takes images" in events[-1]["text"]
    assert [bool(cache_points(r)) for r in bedrock.requests[before:]] == [True, False]
    assert AssistantApi._assistant_uncached == {GPT}
    assert api._assistant_chat("demo").messages[-1]["content"] == [{"text": assistant_api.IMAGE_GONE}, {"text": "and this one?"}]


@pytest.mark.parametrize("reported, counted", [
    # No cache fields: a model that caches nothing (openai.gpt-oss-120b-1:0), with Bedrock's total and without it.
    ({"inputTokens": 240, "outputTokens": 74, "totalTokens": 314}, (240, 74, 0, 0)),
    ({"inputTokens": 240, "outputTokens": 74}, (240, 74, 0, 0)),
    # Cache fields that are all zero (us.openai.gpt-6.2-sol on a short request).
    ({"inputTokens": 9, "outputTokens": 5, "totalTokens": 14, "cacheReadInputTokens": 0, "cacheWriteInputTokens": 0}, (9, 5, 0, 0)),
    # Cached tokens apart from inputTokens, as Bedrock reports them for Claude and for us.openai.gpt-6.2-sol alike.
    ({"inputTokens": 2, "outputTokens": 35, "totalTokens": 2498, "cacheReadInputTokens": 0, "cacheWriteInputTokens": 2461}, (2463, 35, 0, 2461)),
    ({"inputTokens": 4, "outputTokens": 10, "cacheReadInputTokens": 900, "cacheWriteInputTokens": 30}, (934, 10, 900, 30)),
    # Cached tokens inside inputTokens, which the total shows: they are input once, not twice.
    ({"inputTokens": 2463, "outputTokens": 35, "totalTokens": 2498, "cacheReadInputTokens": 2400, "cacheWriteInputTokens": 61}, (2463, 35, 2400, 61)),
    ({"inputTokens": 2463, "outputTokens": 35, "totalTokens": 2498, "cacheReadInputTokens": 2400}, (2463, 35, 2400, 0)),
])
def test_the_token_count_is_right_however_the_model_reports_what_it_cached(reported, counted):
    chat = assistant_api.Chat("demo")
    chat.count(reported)
    assert chat.usage == dict(zip(("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"), counted))
    chat.count(reported)                                                             # and they add up over calls
    assert chat.usage["input_tokens"] == 2 * counted[0] and chat.usage["cache_read_tokens"] == 2 * counted[2]


class DraftingBedrock:
    """The model behind a drafting call: answers each non-streamed request with the next content it was given,
    and keeps every request. `refuses` reads a request and says what is wrong with it, if anything."""

    def __init__(self, answers, refuses=None, code="ValidationException"):
        self.answers, self.refuses, self.code, self.requests, self.clients = list(answers), refuses, code, [], []

    def client(self, *args, **kwargs):
        self.clients.append((args, kwargs))
        return self

    def converse(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        problem = self.refuses(kwargs) if self.refuses else None
        if problem:
            raise refusal(problem, self.code, "Converse")
        return {"output": {"message": {"role": "assistant", "content": self.answers.pop(0)}}, "stopReason": "tool_use",
                "usage": {"inputTokens": 180, "outputTokens": 117, "totalTokens": 297}}


DRAFT = {"title": "Pause the game with P", "body": "Pressing `P` pauses.\n\n- [ ] P toggles pause", "kind": "task"}
DRAFT_CALL = {"toolUse": {"toolUseId": "call_b082abd4", "name": "draft_issue", "input": DRAFT}}
DRAFT_ASK = [{"role": "user", "content": [{"text": "let me pause the game with P"}]}]
# Not Anthropic's wording: neither `tool_choice` nor `toolChoice` is in it.
NO_FORCED_TOOL = "This model can't be made to call one particular function. Remove that setting and try again."


def forced(request):
    return "tool" in request["toolConfig"]["toolChoice"]


def drafted_by(model_id):
    return Api("", [])._assistant_complete(model_id, "Draft an issue.", DRAFT_ASK, [assistant_api.DRAFT_TOOL], "draft_issue")


def test_a_model_that_refuses_a_forced_tool_choice_in_its_own_words_is_asked_unforced_and_remembered(monkeypatch):
    bedrock = DraftingBedrock([[DRAFT_CALL], [DRAFT_CALL]], refuses=lambda request: NO_FORCED_TOOL if forced(request) else None)
    monkeypatch.setattr(assistant_api.boto3, "client", bedrock.client)
    assert drafted_by(GPT) == DRAFT
    refused, unforced = bedrock.requests
    assert refused["toolConfig"]["toolChoice"] == {"tool": {"name": "draft_issue"}} and refused["system"] == [{"text": "Draft an issue."}]
    assert unforced == {"modelId": GPT, "messages": DRAFT_ASK, "inferenceConfig": {"maxTokens": 2000},
                        "system": [{"text": "Draft an issue.\n\nAnswer only by calling the draft_issue tool. Do not reply in text."}],
                        "toolConfig": {"tools": [assistant_api.DRAFT_TOOL], "toolChoice": {"auto": {}}}}
    assert AssistantApi._assistant_unforced == {GPT}
    # The refused call isn't repeated: the next draft is one unforced request. Another model is still forced.
    assert drafted_by(GPT) == DRAFT and bedrock.requests[2:] == [unforced]
    bedrock.answers, bedrock.refuses = [[DRAFT_CALL]], None
    assert drafted_by(CLAUDE) == DRAFT and forced(bedrock.requests[-1]) and len(bedrock.requests) == 4


def test_a_refusal_that_is_not_about_the_forced_choice_is_raised_and_nothing_is_remembered(monkeypatch):
    # Invalid with and without the forced choice: asked twice, and the second error is the one raised.
    bedrock = DraftingBedrock([], refuses=lambda request: "The input is too long." if forced(request) else "The input is still too long.")
    monkeypatch.setattr(assistant_api.boto3, "client", bedrock.client)
    with pytest.raises(ClientError, match="The input is still too long."):
        drafted_by(GPT)
    assert [forced(r) for r in bedrock.requests] == [True, False] and AssistantApi._assistant_unforced == set()

    # Anything but a request Bedrock calls invalid is raised as it is, after one request.
    for code in ("ThrottlingException", "AccessDeniedException", "ModelTimeoutException"):
        bedrock = DraftingBedrock([], refuses=lambda request: "Not now.", code=code)
        monkeypatch.setattr(assistant_api.boto3, "client", bedrock.client)
        with pytest.raises(ClientError, match="Not now."):
            drafted_by(GPT)
        assert [forced(r) for r in bedrock.requests] == [True] and AssistantApi._assistant_unforced == set()


def test_a_draft_is_read_from_an_answer_that_holds_more_than_the_tool_call(origin, monkeypatch):
    # As openai.gpt-oss-120b-1:0 answers a forced call: its reasoning, then the tool call.
    reasoning = {"reasoningContent": {"reasoningText": {"text": "The user wants a pause key. Draft a task."}}}
    bedrock = DraftingBedrock([[reasoning, DRAFT_CALL], [{"text": "Here is a draft."}], [reasoning, {"text": "Calling it."}, DRAFT_CALL]])
    monkeypatch.setattr(assistant_api.boto3, "client", bedrock.client)
    api = Api(origin, [])
    api.settings["model_id"] = GPT
    drafted = api.assistant_draft_issue("demo", "let me pause the game with P")
    assert drafted == {**DRAFT, "depends_on": [], "model_id": GPT} and [forced(r) for r in bedrock.requests] == [True]
    # A model that took the forced choice and still answered in text is asked again, unforced, and is not remembered.
    assert api.assistant_draft_issue("demo", "let me pause the game with P")["title"] == DRAFT["title"]
    assert [forced(r) for r in bedrock.requests] == [True, True, False] and AssistantApi._assistant_unforced == set()
    # One that never calls the tool is given up on: forced once, then unforced twice, as before.
    bedrock.answers = [[{"text": "No."}]] * 3
    with pytest.raises(RuntimeError, match="didn't return a draft"):
        api.assistant_draft_issue("demo", "let me pause the game with P")
    assert [forced(r) for r in bedrock.requests[3:]] == [True, False, False]
    # And one that refuses the forced choice gets the same two unforced attempts.
    bedrock.requests, bedrock.answers = [], [[{"text": "No."}], [DRAFT_CALL]]
    bedrock.refuses = lambda request: NO_FORCED_TOOL if forced(request) else None
    assert api.assistant_draft_issue("demo", "let me pause the game with P")["title"] == DRAFT["title"]
    assert [forced(r) for r in bedrock.requests] == [True, False, False] and AssistantApi._assistant_unforced == {GPT}


def test_what_a_claude_model_is_sent_has_not_changed(monkeypatch):
    """The two requests, written out as they were before the Assistant worked on any other provider's model."""
    point = {"cachePoint": {"type": "default"}}
    asked = [{"role": "user", "content": [{"text": "how does tetris drop pieces?"}]}]
    bedrock = StreamedBedrock([[*text_block("It drops by `ROWS`."), *stream_end("end_turn")]])
    monkeypatch.setattr(assistant_api.boto3, "client", bedrock.client)
    assert converse(CLAUDE, asked)[0] == {"role": "assistant", "content": [{"text": "It drops by `ROWS`."}]}
    assert bedrock.requests == [{
        "modelId": CLAUDE,
        "system": [{"text": assistant_api.SYSTEM}, point, {"text": "\n\nProject: demo\nLocal checkout: nothing checked out yet"}],
        "messages": [{"role": "user", "content": [{"text": "how does tetris drop pieces?"}, point]}],
        "toolConfig": {"tools": [*assistant_api.TOOLS, point]},
        "inferenceConfig": {"maxTokens": 16_000}}]
    assert asked == [{"role": "user", "content": [{"text": "how does tetris drop pieces?"}]}]       # the caller's list is left alone
    (args, kwargs), = bedrock.clients
    assert args == ("bedrock-runtime",) and kwargs["region_name"] == "us-west-2" and sorted(kwargs) == ["config", "region_name"]
    assert (kwargs["config"].read_timeout, kwargs["config"].retries) == (300, {"max_attempts": 3})
    assert AssistantApi._assistant_uncached == set()

    drafting = DraftingBedrock([[DRAFT_CALL], [DRAFT_CALL]])
    monkeypatch.setattr(assistant_api.boto3, "client", drafting.client)
    assert drafted_by(CLAUDE) == DRAFT
    assert Api("", [])._assistant_complete(CLAUDE, "Draft the issues.", DRAFT_ASK, [assistant_api.DRAFTS_TOOL, assistant_api.DRAFT_TOOL],
                                           "draft_issue", max_tokens=8000) == DRAFT
    assert drafting.requests == [
        {"modelId": CLAUDE, "system": [{"text": "Draft an issue."}], "messages": DRAFT_ASK,
         "toolConfig": {"tools": [assistant_api.DRAFT_TOOL], "toolChoice": {"tool": {"name": "draft_issue"}}},
         "inferenceConfig": {"maxTokens": 2000}},
        {"modelId": CLAUDE, "system": [{"text": "Draft the issues."}], "messages": DRAFT_ASK,
         "toolConfig": {"tools": [assistant_api.DRAFTS_TOOL, assistant_api.DRAFT_TOOL], "toolChoice": {"tool": {"name": "draft_issue"}}},
         "inferenceConfig": {"maxTokens": 8000}}]
    (args, kwargs), _ = drafting.clients
    assert args == ("bedrock-runtime",) and kwargs["region_name"] == "us-west-2" and sorted(kwargs) == ["config", "region_name"]
    assert (kwargs["config"].read_timeout, kwargs["config"].retries) == (120, {"max_attempts": 3})
    assert AssistantApi._assistant_unforced == set()

    # A Claude model that does refuse the forced choice, in Anthropic's words, is asked as it was: once unforced.
    drafting = DraftingBedrock([[DRAFT_CALL]], refuses=lambda request: "tool_choice: forced tool use is not supported" if forced(request) else None)
    monkeypatch.setattr(assistant_api.boto3, "client", drafting.client)
    assert drafted_by("us.anthropic.claude-fable-5-2") == DRAFT and AssistantApi._assistant_unforced == {"us.anthropic.claude-fable-5-2"}
    assert [r["toolConfig"]["toolChoice"] for r in drafting.requests] == [{"tool": {"name": "draft_issue"}}, {"auto": {}}]
    assert [r["system"][0]["text"] for r in drafting.requests] == [
        "Draft an issue.", "Draft an issue.\n\nAnswer only by calling the draft_issue tool. Do not reply in text."]


def saved(api, item_id=""):
    """The conversation's file, as it is on disk."""
    return json.loads(api._assistant_chat("demo", item_id).path.read_text())


def unnumbered(record):
    """A conversation's record without the events' version numbers, which count changes and start again when it is loaded."""
    return {**record, "events": [{k: v for k, v in e.items() if k != "v"} for e in record["events"]]}


def answered(api, item_id=""):
    """Wait for the answer in a project's or an item's chat."""
    deadline = time.time() + 20
    while api.assistant_poll("demo", item_id=item_id)["running"]:
        assert time.time() < deadline, "the assistant never finished"
        time.sleep(0.02)


def test_a_conversation_has_an_id_a_title_and_times_that_are_saved_with_it(origin, monkeypatch):
    api = Api(origin, [[{"text": "It drops by `ROWS`."}], [{"text": "Yes."}], [{"text": "Still yes."}]])
    moved, replace = [], Path.replace
    monkeypatch.setattr(Path, "replace", lambda self, target: (moved.append((self.name, Path(target).name)), replace(self, target))[1])
    started = time.time()
    api.assistant_send("demo", "how does tetris drop pieces?")
    finish(api)
    first = saved(api)
    assert sorted(first) == ["active_at", "created_at", "events", "id", "messages", "title", "usage"]
    assert len(first["id"]) == 32 and int(first["id"], 16) >= 0 and first["title"] == "how does tetris drop pieces?"
    assert started <= first["created_at"] <= first["active_at"] <= time.time()
    assert (first["created_at"], first["active_at"]) == (first["events"][0]["at"], first["events"][-1]["at"])
    chat = api._assistant_chat("demo")
    assert unnumbered(chat.record()) == unnumbered(first)
    assert moved == [("demo.tmp", "demo.json")] and not chat.path.with_suffix(".tmp").exists()      # written whole, then put in place
    assert (chat.id, chat.title, chat.created_at, chat.active_at) == tuple(first[k] for k in ("id", "title", "created_at", "active_at"))

    # A second message is the same conversation, later: its id, title and start stay as they were.
    time.sleep(0.01)
    api.assistant_send("demo", "is that the only place?")
    finish(api)
    second = saved(api)
    assert (second["id"], second["title"], second["created_at"]) == (first["id"], first["title"], first["created_at"])
    assert second["active_at"] > first["active_at"] and second["active_at"] == second["events"][-1]["at"]

    # So it is after a restart, read from the file.
    AssistantApi._assistant_chats.clear()
    on_disk = api._assistant_chat("demo").path.read_text()
    AssistantApi._assistant_chats.clear()
    chat = api._assistant_chat("demo")
    assert unnumbered(chat.record()) == unnumbered(second) and chat.path.read_text() == on_disk        # loading writes nothing
    time.sleep(0.01)
    api.assistant_send("demo", "sure?")
    finish(api)
    third = saved(api)
    assert (third["id"], third["title"], third["created_at"]) == (first["id"], first["title"], first["created_at"])
    assert third["active_at"] > second["active_at"]

    # None of it is part of what the model is sent.
    assert api.sent[-1][2] == [
        {"role": "user", "content": [{"text": "how does tetris drop pieces?"}]}, {"role": "assistant", "content": [{"text": "It drops by `ROWS`."}]},
        {"role": "user", "content": [{"text": "is that the only place?"}]}, {"role": "assistant", "content": [{"text": "Yes."}]},
        {"role": "user", "content": [{"text": "sure?"}]}]
    assert sorted(api.assistant_poll("demo")) == ["events", "running", "usage", "v"]

    # A new chat is another conversation.
    api.assistant_reset("demo")
    assert api._assistant_chat("demo").id != first["id"] and api._assistant_chat("demo").title == ""


def test_a_conversation_is_titled_by_the_start_of_its_first_message(origin):
    title = assistant_api._title
    assert title("how does tetris drop pieces?") == "how does tetris drop pieces?"
    assert title("\n\n   Why  is\tthe build   red? \nIt was green yesterday.\n") == "Why is the build red?"
    assert title("") == title("  \n\t\n") == "Untitled conversation"
    long = " ".join(["please look at the failing checks"] * 6)[:200]
    assert len(long) == 200 and title(long) == "please look at the failing checks please look at the…"
    assert title("x" * 60) == "x" * 60 and title("x" * 61) == "x" * 59 + "…"          # nowhere to break: cut to fit
    assert title("a" * 59 + " b") == "a" * 59 + "…" and title("a" * 57 + " bcd") == "a" * 57 + "…"
    for text in (long, "word " * 40, "x" * 200, "ab " * 70):
        assert len(title(text)) <= 60 and title(text).endswith("…") and not title(text)[:-1].endswith(" ")

    # The chat takes it from the first message and keeps it.
    api = Api(origin, [[{"text": "Looking."}], [{"text": "Done."}]])
    api.assistant_send("demo", f"{long}\nand then tell me why")
    finish(api)
    assert saved(api)["title"] == "please look at the failing checks please look at the…"
    api.assistant_send("demo", "a later message is not the title")
    finish(api)
    assert saved(api)["title"] == "please look at the failing checks please look at the…"

    # Screenshots alone say nothing to make a title of, and a later message with words doesn't change that.
    api.assistant_reset("demo")
    api.script = [[{"text": "A board."}], [{"text": "The Done column."}]]
    api.assistant_send("demo", "", images=[shot()])
    finish(api)
    assert saved(api)["title"] == "Untitled conversation"
    api.assistant_send("demo", "what is wrong with this column?")
    finish(api)
    assert saved(api)["title"] == "Untitled conversation"


@pytest.mark.parametrize("item_id", ["", "7"])
def test_a_conversation_saved_before_it_had_an_id_carries_on_as_the_current_one(origin, tmp_path, item_id):
    asked = "what is wrong with this column?\nIt was fine yesterday."
    old = {
        "messages": [{"role": "user", "content": [{"image": {"format": "png", "source": {"file": "0123456789ab.png"}}}, {"text": asked}]},
                     {"role": "assistant", "content": [{"text": "The Done column is empty."}]}],
        "events": [{"id": "aaaaaaaaaa", "type": "user", "v": 1, "at": 1_700_000_000.5, "text": asked,
                    "images": [{"id": "0123456789ab.png", "name": "board.png"}]},
                   {"id": "bbbbbbbbbb", "type": "text", "v": 2, "at": 1_700_000_042.25, "text": "The Done column is empty."}],
        "usage": {"input_tokens": 120, "output_tokens": 9, "cache_read_tokens": 100, "cache_write_tokens": 0}}
    chats = tmp_path / "chats"
    path = chats / "demo" / "items" / "7.json" if item_id else chats / "demo.json"
    images = path.with_suffix(".images")
    images.mkdir(parents=True)
    (images / "0123456789ab.png").write_bytes(PNG)
    path.write_text(json.dumps(old))
    before = sorted(str(p.relative_to(chats)) for p in chats.rglob("*"))

    # It opens as the current conversation, with everything in it, and opening it changes nothing on disk.
    api = Api(origin, [[{"text": "Since the last deploy."}]])
    opened = api.assistant_open("demo", item_id)
    assert opened["events"] == old["events"] and opened["usage"] == old["usage"] and not opened["running"]
    assert api.assistant_image("demo", "0123456789ab.png", item_id) == f"data:image/png;base64,{PNG_BASE64}"
    chat = api._assistant_chat("demo", item_id)
    assert (chat.path, chat.images) == (path, images) and json.loads(path.read_text()) == old
    assert sorted(str(p.relative_to(chats)) for p in chats.rglob("*")) == before
    assert len(chat.id) == 32 and chat.title == "what is wrong with this column?"
    assert (chat.created_at, chat.active_at) == (1_700_000_000.5, 1_700_000_042.25)
    conversation_id = chat.id

    # The next message continues it: the model is sent what was said before, screenshot included.
    api.assistant_send("demo", "since when?", item_id)
    answered(api, item_id)
    assert api.sent[-1][2] == [
        {"role": "user", "content": [{"image": {"format": "png", "source": {"bytes": PNG}}}, {"text": asked}]},
        old["messages"][1], {"role": "user", "content": [{"text": "since when?"}]}]
    events = api.assistant_open("demo", item_id)["events"]
    assert events[:2] == old["events"] and [e["type"] for e in events[2:]] == ["user", "text"]

    # From then on its file has the new fields, around what it held.
    now = json.loads(path.read_text())
    assert sorted(now) == ["active_at", "created_at", "events", "id", "messages", "title", "usage"]
    assert (now["id"], now["title"], now["created_at"]) == (conversation_id, "what is wrong with this column?", 1_700_000_000.5)
    assert now["active_at"] == now["events"][-1]["at"] > 1_700_000_042.25
    assert now["messages"][:2] == old["messages"] and now["events"][:2] == old["events"] and len(now["messages"]) == 4
    assert now["usage"] == old["usage"]             # the test double reports no tokens
    assert [f.read_bytes() for f in images.iterdir()] == [PNG]
    assert not [p for p in tmp_path.rglob("history*")]

    # And it is that conversation after a restart.
    AssistantApi._assistant_chats.clear()
    assert unnumbered(api._assistant_chat("demo", item_id).record()) == unnumbered(now)


def test_an_older_conversation_without_times_or_words_is_still_given_its_fields(tmp_path):
    chats = tmp_path / "chats"
    chats.mkdir()

    # Events that carry no time: the file's own age stands in. Screenshots alone: no words for a title.
    (chats / "demo.json").write_text(json.dumps({
        "messages": [{"role": "user", "content": [{"image": {"format": "png", "source": {"file": "0123456789ab.png"}}}]},
                     {"role": "assistant", "content": [{"text": "A board."}]}],
        "events": [{"id": "aaaaaaaaaa", "type": "user", "v": 1, "text": "", "images": [{"id": "0123456789ab.png", "name": "board.png"}]},
                   {"id": "bbbbbbbbbb", "type": "text", "v": 2, "text": "A board."}]}))
    written = (chats / "demo.json").stat().st_mtime
    chat = assistant_api.Chat("demo")
    assert chat.title == "Untitled conversation" and chat.created_at == chat.active_at == written and len(chat.id) == 32

    # Nothing said by the person yet (only what the app noted): the first message will name it.
    (chats / "other.json").write_text(json.dumps({"messages": [], "events": [{"id": "cccccccccc", "type": "note", "v": 1, "at": 5.0, "text": "Stopped."}]}))
    chat = assistant_api.Chat("other")
    assert chat.title == "" and (chat.created_at, chat.active_at) == (5.0, 5.0)

    # No file at all: a new conversation, starting now.
    before = time.time()
    chat = assistant_api.Chat("fresh")
    assert chat.title == "" and before <= chat.created_at == chat.active_at <= time.time() and not chat.path.exists()
