"""The Factory assistant: the tool loop, with the model scripted and a local git repo as GitHub."""

import base64
import json
import subprocess
import threading
import time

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
    _factory_lock = threading.RLock()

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

    def _assistant_converse(self, model_id, system, messages, on_text, should_stop, on_tool=None):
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
    # Until a model is chosen for the assistant it follows the agents' one: the picker's "Default model".
    opened = api.assistant_open("demo")
    assert (opened["model_id"], opened["assistant_model_id"], opened["default_model_id"]) == (
        "us.anthropic.claude-fable-5-2", "", "us.anthropic.claude-fable-5-2")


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
                     "model_id": "us.anthropic.claude-sonnet-5"}
    assert seen["text"] == "let me pause the game" and seen["tool"] == "draft_issue"
    assert "- Tetris" in seen["system"]                       # what's already filed, so it isn't duplicated
    with pytest.raises(ValueError):
        api.assistant_draft_issue("demo", "  ")
    api._assistant_complete = lambda *a: {"title": "", "body": "x", "kind": "prd"}
    with pytest.raises(RuntimeError, match="draft"):
        api.assistant_draft_issue("demo", "something")


def test_the_chat_files_an_issue_only_after_confirmation(origin):
    api = Api(origin, [
        [use("create_issue", title="Add a pause button", body="Pause with P.", kind="task")],
        [use("create_issue", title="Add sound", body="Beep on line clear.")],
        [{"text": "Filed."}],
    ])
    filed = []
    api.factory_create_issue = lambda pid, title, body, prd, queue: filed.append((pid, title, body, prd, queue)) or {"item_id": "9", "url": "https://github.com/acme/web/issues/9"}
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
    finish(api)
    assert filed == [("demo", "Add a pause button", "Pause with P.", False, True)]
    ok, declined = results(api)
    assert "Filed issue 9" in ok["content"][0]["text"] and declined["status"] == "error"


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
        {"image": {"format": "jpeg", "source": {"bytes": JPEG}}}, {"text": "what colour is the header?"}]}]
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
