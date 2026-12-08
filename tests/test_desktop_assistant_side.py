"""Side chats of the Factory assistant: a second conversation opened from the current one, to ask a follow-up
about it. The model is scripted behind the real request (a fake Bedrock client), so what is checked is what
would be sent: the side chat's own instructions with the main conversation in them, its own messages, and
tools that only read. The main conversation is the same before and after, answering or not."""

import copy
import json
import subprocess
import threading
import time

import pytest

from desktop import assistant_api
from desktop.assistant_api import AssistantApi


class Bedrock:
    """A scripted model for the main chat and one for the side chat: a request is the side chat's when its
    instructions begin with SIDE_SYSTEM. Every request is kept as it was sent. With an event in `hold`, an
    answer stops after its first word, as a model that is still streaming, until the event is set;
    `streaming` says that the first word has arrived."""

    def __init__(self, main=(), side=()):
        self.answers = {"main": list(main), "side": list(side)}
        self.requests = {"main": [], "side": []}
        self.hold = {"main": None, "side": None}
        self.streaming = {"main": threading.Event(), "side": threading.Event()}

    def converse_stream(self, **request):
        which = "side" if request["system"][0]["text"] == assistant_api.SIDE_SYSTEM else "main"
        self.requests[which].append(copy.deepcopy(request))
        blocks, hold = self.answers[which].pop(0), self.hold[which]

        def stream():
            yield {"messageStart": {"role": "assistant"}}
            for block in blocks:
                if "toolUse" in block:
                    call = block["toolUse"]
                    yield {"contentBlockStart": {"start": {"toolUse": {"toolUseId": call["toolUseId"], "name": call["name"]}}}}
                    yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(call["input"])}}}}
                else:
                    first, space, rest = block["text"].partition(" ")
                    yield {"contentBlockDelta": {"delta": {"text": first}}}
                    if hold is not None:
                        self.streaming[which].set()
                        assert hold.wait(30), "the answer was never let go on"
                    if rest:
                        yield {"contentBlockDelta": {"delta": {"text": space + rest}}}
                yield {"contentBlockStop": {}}
            reason = "tool_use" if any("toolUse" in block for block in blocks) else "end_turn"
            yield {"messageStop": {"stopReason": reason}}
            yield {"metadata": {"usage": {"inputTokens": 100, "outputTokens": 10, "totalTokens": 110}}}
        return {"stream": stream()}


class Api(AssistantApi):
    def __init__(self, repo_url=""):
        self.settings = {"region": "us-west-2"}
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

    def factory_item(self, project_id, item_id):
        return {"item_id": item_id, "title": "Tetris", "kind": "task", "status": "IN_REVIEW", "body": "Add tetris."}


def use(name, **args):
    return {"toolUse": {"toolUseId": f"t-{name}-{time.time_ns()}", "name": name, "input": args}}


@pytest.fixture(autouse=True)
def local_state(tmp_path, monkeypatch):
    monkeypatch.setattr(assistant_api, "WORKSPACES", tmp_path / "workspaces")
    monkeypatch.setattr(assistant_api, "CHATS", tmp_path / "chats")
    monkeypatch.setattr(assistant_api.secrets, "github_token", lambda project=None: "")
    monkeypatch.setattr(AssistantApi, "_assistant_chats", {})
    monkeypatch.setattr(AssistantApi, "_assistant_uncached", set())
    monkeypatch.setattr(AssistantApi, "_assistant_unforced", set())
    monkeypatch.setattr(AssistantApi, "_assistant_past", None)


@pytest.fixture
def bedrock(monkeypatch):
    model = Bedrock()
    monkeypatch.setattr(assistant_api.boto3, "client", lambda *a, **k: model)
    yield model
    for hold in model.hold.values():      # let go of an answer a failed test left waiting
        if hold is not None:
            hold.set()


def wait_for(done, what, timeout=20):
    deadline = time.time() + timeout
    while not done():
        assert time.time() < deadline, f"never happened: {what}"
        time.sleep(0.01)


def finish(api, item=""):
    """Wait for the main chat's answer, and return its events."""
    wait_for(lambda: not api.assistant_poll("demo", 0, item)["running"], "the main chat finished")
    return api.assistant_poll("demo", 0, item)["events"]


def finish_side(api, side, item=""):
    """Wait for the side chat's answer, and return its events."""
    wait_for(lambda: not api.assistant_side_poll("demo", side["id"], 0, item)["running"], "the side chat finished")
    return api.assistant_side_poll("demo", side["id"], 0, item)["events"]


def said(events):
    return [(e["type"], e.get("text") or e.get("name")) for e in events]


def parent_state(api, item=""):
    """Everything of the main conversation that a side chat could have touched: what it holds in memory, and
    every file under the chats' folder with its content."""
    chat = api._assistant_chat("demo", item)
    with chat.lock:
        held = copy.deepcopy({"id": chat.id, "messages": chat.messages, "events": chat.events, "v": chat.version,
                              "running": chat.running, "stop": chat.stop, "usage": chat.usage, "title": chat.title})
    root = assistant_api.CHATS
    files = {str(f.relative_to(root)): f.read_bytes() for f in sorted(root.rglob("*")) if f.is_file()} if root.exists() else {}
    return held, files


def test_a_side_chat_answers_from_the_idle_parent_and_nothing_of_it_reaches_the_parent(bedrock):
    api = Api()
    bedrock.answers["main"] = [[{"text": "Looking."}, use("factory_items")], [{"text": "Item 1 adds Tetris, in pull request 7."}],
                               [{"text": "Yes, it is in review."}]]
    api.assistant_send("demo", "what are the agents working on?")
    assert said(finish(api)) == [("user", "what are the agents working on?"), ("text", "Looking."), ("tool", "factory_items"),
                                 ("text", "Item 1 adds Tetris, in pull request 7.")]
    before = parent_state(api)
    parent_id = api._assistant_chat("demo").id

    # Opening it is an action of its own. It is linked to the conversation it was opened from, and starts empty.
    side = api.assistant_side_open("demo")
    assert side["parent"] == parent_id and side["id"] != parent_id
    assert (side["events"], side["v"], side["running"]) == ([], 0, False)
    assert parent_state(api) == before

    bedrock.answers["side"] = [[{"text": "It means the pull request is waiting for your review."}]]
    sent = api.assistant_side_send("demo", side["id"], "  what does that mean for me?  ")
    assert said(sent["events"])[0] == ("user", "what does that mean for me?")
    events = finish_side(api, side)
    # The question and the answer are the side chat's transcript.
    assert said(events) == [("user", "what does that mean for me?"), ("text", "It means the pull request is waiting for your review.")]

    # What the model was sent: the side chat's instructions, then the main conversation as the person sees it.
    request, = bedrock.requests["side"]
    fixed, _, now = request["system"]
    assert fixed == {"text": assistant_api.SIDE_SYSTEM} and "cachePoint" in _
    told = now["text"]
    assert "Project: demo" in told and "The main conversation so far (the assistant there is not answering now):" in told
    assert "Person: what are the agents working on?" in told
    assert "Assistant: Looking." in told and "Assistant: Item 1 adds Tetris, in pull request 7." in told
    assert "[The assistant used factory_items: done]\nid | status | kind | title | branch | pull request\n1 | " in told
    assert told.index("Person: what are") < told.index("Assistant: Looking.") < told.index("factory_items: done") < told.index("Item 1 adds")
    # Its messages are the side chat's alone: the parent's turns are context, not turns of this conversation.
    assert [(m["role"], [b for b in m["content"] if "cachePoint" not in b]) for m in request["messages"]] == [
        ("user", [{"text": "what does that mean for me?"}])]
    # It is offered the tools that read, and no other.
    offered = [t["toolSpec"]["name"] for t in request["toolConfig"]["tools"] if "toolSpec" in t]
    assert offered == ["factory_items", "factory_item", "list_files", "read_file", "search", "project_settings"]

    # The parent is exactly what it was: no turn, no event, no token counted, no file written or changed.
    assert parent_state(api) == before
    assert api.assistant_poll("demo", before[0]["v"]) == {"events": [], "v": before[0]["v"], "running": False, "usage": before[0]["usage"]}
    assert len(bedrock.requests["main"]) == 2

    # A second question goes on from the first, in the side chat.
    bedrock.answers["side"] = [[{"text": "Open the item and press Approve."}]]
    api.assistant_side_send("demo", side["id"], "how?")
    assert [e["type"] for e in finish_side(api, side)] == ["user", "text", "user", "text"]
    assert [m["role"] for m in bedrock.requests["side"][-1]["messages"]] == ["user", "assistant", "user"]

    # Closing it leaves the person in the same conversation, as it was. The side chat is gone.
    assert api.assistant_side_close("demo", side["id"]) is None
    assert parent_state(api) == before and api._assistant_chat("demo").id == parent_id
    assert said(api.assistant_open("demo")["events"]) == said(before[0]["events"])
    with pytest.raises(ValueError, match="That side chat is closed"):
        api.assistant_side_poll("demo", side["id"])

    # And the parent goes on where it was: the model there is sent nothing that was said in the side chat.
    api.assistant_send("demo", "is it ready to review?")
    assert finish(api)[-1]["text"] == "Yes, it is in review."
    sent = json.dumps(bedrock.requests["main"][-1])
    assert "is it ready to review?" in sent and "what does that mean for me" not in sent and "press Approve" not in sent
    assert [m["role"] for m in bedrock.requests["main"][-1]["messages"]] == ["user", "assistant", "user", "assistant", "user"]
    saved = (assistant_api.CHATS / "demo.json").read_text()
    assert "what does that mean for me" not in saved and "press Approve" not in saved


def test_a_side_chat_does_not_interrupt_a_parent_that_is_still_answering(bedrock):
    api = Api()
    bedrock.hold["main"] = threading.Event()
    bedrock.answers["main"] = [[{"text": "Reading the board, then I will list what is in review."}]]
    api.assistant_send("demo", "what is in review?")
    assert bedrock.streaming["main"].wait(20)
    wait_for(lambda: said(api.assistant_poll("demo")["events"])[-1] == ("text", "Reading"), "the first word arrived")
    before = parent_state(api)
    assert before[0]["running"] and not before[0]["stop"] and before[0]["messages"] == [
        {"role": "user", "content": [{"text": "what is in review?"}]}]

    # Opened, asked and answered while the parent's answer is in the middle of arriving.
    side = api.assistant_side_open("demo")
    assert side["parent"] == before[0]["id"] and parent_state(api) == before
    bedrock.answers["side"] = [[{"text": "In review means a pull request is open and waits for you."}]]
    api.assistant_side_send("demo", side["id"], "what does in review mean?")
    events = finish_side(api, side)
    assert said(events) == [("user", "what does in review mean?"), ("text", "In review means a pull request is open and waits for you.")]

    # It was told what the parent had been asked and how far its answer had come.
    told = bedrock.requests["side"][0]["system"][-1]["text"]
    assert "The main conversation so far (the assistant there is still working on its answer):" in told
    assert told.endswith("Person: what is in review?\n\nAssistant: Reading")

    # The parent is still answering, the same answer, and was neither stopped nor given a turn.
    assert parent_state(api) == before
    assert api.assistant_poll("demo", before[0]["v"]) == {"events": [], "v": before[0]["v"], "running": True, "usage": before[0]["usage"]}
    assert len(bedrock.requests["main"]) == 1

    # Closing it, too, leaves the parent answering, in the same conversation.
    api.assistant_side_close("demo", side["id"])
    assert parent_state(api) == before and api._assistant_chat("demo").id == before[0]["id"]

    # Let go on, it finishes the answer it was giving.
    bedrock.hold["main"].set()
    assert said(finish(api)) == [("user", "what is in review?"), ("text", "Reading the board, then I will list what is in review.")]
    chat = api._assistant_chat("demo")
    assert chat.messages == [{"role": "user", "content": [{"text": "what is in review?"}]},
                             {"role": "assistant", "content": [{"text": "Reading the board, then I will list what is in review."}]}]
    assert "in review mean" not in (assistant_api.CHATS / "demo.json").read_text()


def test_the_parent_can_finish_and_be_stopped_while_the_side_chat_is_answering(bedrock):
    api = Api()
    bedrock.answers["main"] = [[{"text": "Item 1 is in review."}], [{"text": "Still in review."}]]
    api.assistant_send("demo", "what is in review?")
    finish(api)
    side = api.assistant_side_open("demo")
    bedrock.hold["side"] = threading.Event()
    bedrock.answers["side"] = [[{"text": "It waits for your review."}]]
    api.assistant_side_send("demo", side["id"], "and then?")
    assert bedrock.streaming["side"].wait(20)
    with pytest.raises(RuntimeError, match="The side chat is still answering"):
        api.assistant_side_send("demo", side["id"], "hello?")

    # The parent takes a message and answers it while the side chat is in the middle of its own answer.
    api.assistant_send("demo", "still?")
    assert said(finish(api))[-2:] == [("user", "still?"), ("text", "Still in review.")]
    assert "and then?" not in json.dumps(bedrock.requests["main"][-1])
    # Stopping the parent, which has nothing to stop now, does not stop the side chat.
    api.assistant_stop("demo")
    assert api.assistant_side_poll("demo", side["id"])["running"]

    # Stopping the side chat stops its answer and nothing else.
    before = parent_state(api)
    api.assistant_side_stop("demo", side["id"])
    events = finish_side(api, side)
    assert said(events) == [("user", "and then?"), ("text", "It"), ("note", "Stopped.")]
    bedrock.hold["side"].set()
    after = parent_state(api)
    assert {**after[0], "stop": False} == {**before[0], "stop": False} and after[1] == before[1]
    assert [e["type"] for e in api.assistant_poll("demo")["events"]] == ["user", "text", "user", "text"]


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def origin(tmp_path):
    """A bare repo with a main branch that has one source file."""
    work = tmp_path / "work"
    (work / "src").mkdir(parents=True)
    git(work, "init", "-q", "-b", "main")
    git(work, "config", "user.email", "t@example.com")
    git(work, "config", "user.name", "T")
    (work / "src" / "game.js").write_text("const ROWS = 20;\nfunction drop() { return ROWS; }\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "Add tetris")
    git(tmp_path, "clone", "-q", "--mirror", str(work), str(tmp_path / "origin.git"))
    return tmp_path / "origin"


def test_a_side_chat_reads_the_code_and_the_board_and_does_nothing_else(origin, bedrock):
    api = Api(origin)
    bedrock.answers["main"] = [[use("checkout")], [{"text": "Checked out."}]]
    api.assistant_send("demo", "check out the code")
    finish(api)
    workspace = assistant_api.WORKSPACES / "demo"
    before = parent_state(api)

    side = api.assistant_side_open("demo")
    bedrock.answers["side"] = [
        [use("read_file", path="src/game.js"), use("search", pattern="ROWS"), use("factory_items"),
         use("run_command", command="touch made.txt"), use("checkout", branch="main"), use("create_issue", title="A", body="b")],
        [{"text": "A piece drops by `ROWS`."}]]
    api.assistant_side_send("demo", side["id"], "how far does a piece drop?")
    events = finish_side(api, side)

    # The three that read ran. The three that do something were refused, without asking the person for anything.
    assert [(e["name"], e["state"]) for e in events if e["type"] == "tool"] == [
        ("read_file", "done"), ("search", "done"), ("factory_items", "done"),
        ("run_command", "failed"), ("checkout", "failed"), ("create_issue", "failed")]
    assert not any("ask" in e for e in events) and events[-1]["text"] == "A piece drops by `ROWS`."
    results = [b["toolResult"] for b in bedrock.requests["side"][-1]["messages"][2]["content"] if "toolResult" in b]
    assert "const ROWS = 20;" in results[0]["content"][0]["text"] and "src/game.js:1:" in results[1]["content"][0]["text"]
    for refused, name in zip(results[3:], ["run_command", "checkout", "create_issue"]):
        assert refused["status"] == "error"
        assert refused["content"][0]["text"] == f"{name} cannot be used in a side chat, which only reads. Tell the person to ask for it in the main chat."
    assert not (workspace / "made.txt").exists()

    # The steps the main conversation took are in what the side chat was told, with what they returned.
    told = bedrock.requests["side"][0]["system"][-1]["text"]
    assert "[The assistant used checkout base branch: done]\n" in told and "Assistant: Checked out." in told
    # Its instructions say what it can and cannot do, and none of the tools it lacks is offered.
    rules = " ".join(assistant_api.SIDE_SYSTEM.split())
    assert "Your tools here only read" in rules and "say that it belongs in the main chat" in rules
    assert not {t["toolSpec"]["name"] for t in assistant_api.SIDE_TOOLS} & {"run_command", "checkout", "create_issue", "tell_agent",
                                                                           "close_issue", "open_url", "check_page", "stop_process"}
    # The main chat is still offered every tool, under its own instructions.
    main = bedrock.requests["main"][-1]
    assert main["system"][0] == {"text": assistant_api.SYSTEM}
    assert [t["toolSpec"]["name"] for t in main["toolConfig"]["tools"] if "toolSpec" in t] == [t["toolSpec"]["name"] for t in assistant_api.TOOLS]
    assert parent_state(api) == before


def test_a_long_parent_conversation_is_given_shortened(bedrock, monkeypatch):
    api = Api()
    chat = api._assistant_chat("demo")
    chat.emit("user", text="look at this", images=[{"id": "0123456789ab.png", "name": "page.png"}])
    chat.emit("tool", name="read_file", summary="src/big.js", state="done", output="x" * 5000)
    chat.emit("tool", name="run_command", summary="npm test", state="pending", output="",
              ask={"title": "Run this command?", "code": "npm test", "always": True})
    chat.emit("error", text="Bedrock is throttling requests for this model right now.")
    told = AssistantApi._assistant_side_context(chat)
    assert "Person: [attached 1 screenshot]\nlook at this" in told
    assert "[The assistant used read_file src/big.js: done]\n" + "x" * assistant_api.MAX_SIDE_TOOL_CHARS + "\n[cut: output was longer]" in told
    assert "[The assistant wants to use run_command npm test. It is waiting for the person's approval: Run this command? npm test]" in told
    assert told.endswith("[Bedrock is throttling requests for this model right now.]")

    # Past the limit only the most recent part is given.
    monkeypatch.setattr(assistant_api, "MAX_TRANSCRIPT_CHARS", 300)
    told = AssistantApi._assistant_side_context(chat)
    assert "look at this" not in told and "[earlier output cut]" in told and told.endswith("right now.]")
    # A conversation in which nothing was said has nothing to give.
    assert AssistantApi._assistant_side_context(api._assistant_chat("demo", "7")).endswith("(Nothing has been said in it yet.)")


def test_each_conversation_has_one_side_chat_and_a_closed_one_is_refused(bedrock):
    api = Api()
    bedrock.answers["main"] = [[{"text": "Hello."}], [{"text": "Hello from the item."}]]
    api.assistant_send("demo", "hi")
    api.assistant_send("demo", "hi", "7")
    finish(api), finish(api, "7")

    first = api.assistant_side_open("demo")
    bedrock.hold["side"] = threading.Event()
    bedrock.answers["side"] = [[{"text": "One moment."}]]
    api.assistant_side_send("demo", first["id"], "a question")
    assert bedrock.streaming["side"].wait(20)
    held = api._assistant_chat("demo").side

    # Opening again is a new, empty side chat. The one before it is closed, and its answer stopped.
    second = api.assistant_side_open("demo")
    assert second["id"] != first["id"] and second["parent"] == first["parent"] and second["events"] == []
    wait_for(lambda: not held.running, "the closed side chat stopped answering")
    assert held.events[-1]["text"] == "Stopped."
    bedrock.hold["side"].set()
    bedrock.hold["side"] = None
    for call in (lambda: api.assistant_side_poll("demo", first["id"]), lambda: api.assistant_side_send("demo", first["id"], "more"),
                 lambda: api.assistant_side_stop("demo", first["id"])):
        with pytest.raises(ValueError, match="That side chat is closed. Open a new one from the main chat."):
            call()
    # A late close of the first does nothing to the second.
    api.assistant_side_close("demo", first["id"])
    assert api.assistant_side_poll("demo", second["id"])["events"] == []
    with pytest.raises(ValueError, match="Type a message first"):
        api.assistant_side_send("demo", second["id"], "   ")

    # An item's chat has a side chat of its own, about that item's conversation.
    items = api.assistant_side_open("demo", "7")
    assert items["parent"] == api._assistant_chat("demo", "7").id != second["parent"]
    bedrock.answers["side"] = [[{"text": "It is about item 7."}]]
    api.assistant_side_send("demo", items["id"], "which item?", "7")
    assert said(finish_side(api, items, "7"))[-1] == ("text", "It is about item 7.")
    told = bedrock.requests["side"][-1]["system"][-1]["text"]
    assert "Assistant: Hello from the item." in told and "Item: 7" in told
    assert api.assistant_side_poll("demo", second["id"])["events"] == []      # the project's side chat heard none of it
    with pytest.raises(ValueError, match="That side chat is closed"):
        api.assistant_side_poll("demo", items["id"])                          # and an id is good in its own chat only
    with pytest.raises(ValueError, match="Unknown project"):
        api.assistant_side_open("../demo")


@pytest.mark.parametrize("ended_by", ["new chat", "history", "forget"])
def test_a_side_chat_ends_with_the_conversation_it_was_opened_from(bedrock, ended_by):
    api = Api()
    bedrock.answers["main"] = [[{"text": "First answer."}], [{"text": "Second answer."}]]
    api.assistant_send("demo", "first question")
    finish(api)
    api.assistant_reset("demo")
    past = api.assistant_history("demo")["conversations"][0]["id"]
    api.assistant_send("demo", "second question")
    finish(api)

    side = api.assistant_side_open("demo")
    bedrock.hold["side"] = threading.Event()
    bedrock.answers["side"] = [[{"text": "A long answer."}]]
    api.assistant_side_send("demo", side["id"], "a side question")
    assert bedrock.streaming["side"].wait(20)
    held = api._assistant_chat("demo").side

    if ended_by == "new chat":
        api.assistant_reset("demo")
    elif ended_by == "history":
        assert said(api.assistant_history_open("demo", past)["events"]) == [("user", "first question"), ("text", "First answer.")]
    else:
        api.assistant_forget_project("demo")

    # Its answer is stopped and it cannot be asked anything more.
    wait_for(lambda: not held.running, "the side chat stopped answering")
    bedrock.hold["side"].set()
    with pytest.raises(ValueError, match="That side chat is closed"):
        api.assistant_side_send("demo", side["id"], "still there?")
    # Nothing of it was kept: not in the conversation that was put away, and not in any file.
    root = assistant_api.CHATS
    kept = b"".join(f.read_bytes() for f in root.rglob("*") if f.is_file()) if root.exists() else b""
    assert b"a side question" not in kept and b"A long answer" not in kept
    if ended_by != "forget":
        assert b"second question" in kept
    # The chat's next conversation has no side chat until one is opened on it.
    assert api._assistant_chat("demo").side is None
    fresh = api.assistant_side_open("demo")
    assert fresh["id"] != side["id"] and fresh["parent"] == api._assistant_chat("demo").id and fresh["events"] == []


# ---- a side chat about highlighted text ------------------------------------------------------------------------

def passage(quote):
    """The block a side chat's instructions end with when it was opened about highlighted text."""
    return f"\n\n<highlighted_passage>\n{quote}\n</highlighted_passage>"


@pytest.mark.parametrize("parent", ["idle", "streaming"])
def test_a_side_chat_opened_on_highlighted_text_is_told_that_the_question_is_about_that_passage(bedrock, parent):
    api = Api()
    streaming = parent == "streaming"
    if streaming:
        bedrock.hold["main"] = threading.Event()
    bedrock.answers["main"] = [[{"text": "Item 1 adds Tetris, in pull request 7. It is in review."}]]
    api.assistant_send("demo", "what are the agents working on?")
    if streaming:      # the parent has said its first word and is in the middle of its answer
        assert bedrock.streaming["main"].wait(20)
        wait_for(lambda: said(api.assistant_poll("demo")["events"])[-1] == ("text", "Item"), "the first word arrived")
    else:
        finish(api)
    before = parent_state(api)
    assert before[0]["running"] is streaming

    # The text the person highlighted comes with the call that opens the side chat. It is kept, trimmed, on the
    # side chat alone, which starts empty: the passage is not a message in it, and the parent has none of it.
    side = api.assistant_side_open("demo", "", "  pull request 7. It is\nin review.\n ")
    quote = "pull request 7. It is\nin review."
    assert side["quote"] == quote and side["parent"] == before[0]["id"]
    assert (side["events"], side["v"], side["running"]) == ([], 0, False)
    held = api._assistant_chat("demo").side
    assert held.quote == quote and held.messages == [] and parent_state(api) == before

    bedrock.answers["side"] = [[{"text": "It waits for you to review it."}], [{"text": "Open the item and press Approve."}]]
    api.assistant_side_send("demo", side["id"], "what does this mean?")
    assert said(finish_side(api, side)) == [("user", "what does this mean?"), ("text", "It waits for you to review it.")]

    # What the model was sent: the side chat's instructions, the whole main conversation as before, and after
    # that the passage, marked as what the question is about. The question itself is the only message.
    request, = bedrock.requests["side"]
    fixed, _, now = request["system"]
    assert fixed == {"text": assistant_api.SIDE_SYSTEM} and "cachePoint" in _
    told = now["text"]
    transcript = "Person: what are the agents working on?\n\nAssistant: " + ("Item" if streaming else "Item 1 adds Tetris, in pull request 7. It is in review.")
    state = "the assistant there is still working on its answer" if streaming else "the assistant there is not answering now"
    assert "Project: demo" in told and f"The main conversation so far ({state}):\n\n{transcript}\n\n" in told
    assert told.endswith("The passage the person highlighted in the main conversation. This side chat is about it:" + passage(quote))
    assert told.count("<highlighted_passage>") == 1 and told.index(transcript) < told.index("<highlighted_passage>")
    assert [(m["role"], [b for b in m["content"] if "cachePoint" not in b]) for m in request["messages"]] == [
        ("user", [{"text": "what does this mean?"}])]
    # The instructions say what the block is: when there is a passage, "this" means it first.
    rules = " ".join(assistant_api.SIDE_SYSTEM.split())
    assert "between <highlighted_passage> and </highlighted_passage>" in rules
    assert 'Their question is then about that passage: "this", "that" and "it" mean the passage first' in rules

    # It stays the subject for the life of the side chat: the next question is sent with it too.
    api.assistant_side_send("demo", side["id"], "and what do I do about it?")
    assert said(finish_side(api, side))[-1] == ("text", "Open the item and press Approve.")
    assert bedrock.requests["side"][-1]["system"][-1]["text"].endswith(passage(quote))
    assert [m["role"] for m in bedrock.requests["side"][-1]["messages"]] == ["user", "assistant", "user"]

    # The parent is what it was: no turn, no event, no token counted, nothing stopped, no file written or changed.
    assert parent_state(api) == before
    assert api.assistant_poll("demo", before[0]["v"]) == {"events": [], "v": before[0]["v"], "running": streaming, "usage": before[0]["usage"]}
    assert len(bedrock.requests["main"]) == 1 and "highlighted_passage" not in json.dumps(bedrock.requests["main"])
    api.assistant_side_close("demo", side["id"])
    assert parent_state(api) == before

    # Its answer goes on arriving, or is whole as it was, and nothing of the side chat was written to disk.
    if streaming:
        bedrock.hold["main"].set()
    assert said(finish(api)) == [("user", "what are the agents working on?"), ("text", "Item 1 adds Tetris, in pull request 7. It is in review.")]
    assert [m["role"] for m in api._assistant_chat("demo").messages] == ["user", "assistant"]
    kept = b"".join(f.read_bytes() for f in assistant_api.CHATS.rglob("*") if f.is_file())
    assert b"what does this mean" not in kept and b"highlighted_passage" not in kept and b"press Approve" not in kept
    # The History lists the conversation the person is in, as its current one, and nothing of the side chat.
    [current] = api.assistant_history("demo")["conversations"]
    assert (current["id"], current["current"], current["messages"]) == (before[0]["id"], True, 2)
    assert api.assistant_history_search("demo", "Approve")["conversations"] == []

    # The side chat that is opened next knows nothing of the passage.
    again = api.assistant_side_open("demo")
    assert again["quote"] == "" and api._assistant_chat("demo").side.quote == ""
    bedrock.answers["side"] = [[{"text": "Tetris."}]]
    api.assistant_side_send("demo", again["id"], "which game?")
    finish_side(api, again)
    assert "highlighted_passage" not in bedrock.requests["side"][-1]["system"][-1]["text"]


@pytest.mark.parametrize("selection", [None, "", "  \n\t ", 7])
def test_with_nothing_highlighted_a_side_chat_is_given_what_it_was_given_before(bedrock, selection):
    api = Api()
    bedrock.answers["main"] = [[{"text": "Item 1 adds Tetris."}]]
    api.assistant_send("demo", "what are the agents working on?")
    finish(api)

    # No selection, one of whitespace alone, or something that is not text at all: a side chat about the conversation.
    side = api.assistant_side_open("demo") if selection is None else api.assistant_side_open("demo", "", selection)
    assert side["quote"] == "" and api._assistant_chat("demo").side.quote == ""
    bedrock.answers["side"] = [[{"text": "Tetris."}]]
    api.assistant_side_send("demo", side["id"], "which game?")
    finish_side(api, side)
    fixed, _, now = bedrock.requests["side"][0]["system"]
    # Its instructions end with the main conversation, and no passage is named after it.
    assert fixed == {"text": assistant_api.SIDE_SYSTEM}
    assert now["text"].endswith("\n\n" + AssistantApi._assistant_side_context(api._assistant_chat("demo")))
    assert now["text"].endswith("Person: what are the agents working on?\n\nAssistant: Item 1 adds Tetris.")
    assert "highlighted_passage" not in now["text"] and "The passage the person highlighted" not in now["text"]


def test_an_over_long_highlighted_passage_is_cut_and_marked_as_cut(bedrock):
    api = Api()
    bedrock.answers["main"] = [[{"text": "Here is the log."}]]
    api.assistant_send("demo", "show me the log")
    finish(api)
    limit = assistant_api.MAX_SIDE_QUOTE_CHARS
    assert limit >= assistant_api.MAX_SIDE_TOOL_CHARS      # room for a whole step's output, which is the longest thing to highlight

    # One that is exactly as long as is taken is kept whole.
    whole = api.assistant_side_open("demo", "", "y" * limit)
    assert whole["quote"] == "y" * limit

    side = api.assistant_side_open("demo", "", "\n" + "x" * (limit + 500) + " the end\n")
    cut = "x" * limit + "\n[cut: the highlighted text was longer]"
    assert side["quote"] == cut and api._assistant_chat("demo").side.quote == cut
    bedrock.answers["side"] = [[{"text": "A long line of x."}]]
    api.assistant_side_send("demo", side["id"], "what is this?")
    finish_side(api, side)
    told = bedrock.requests["side"][0]["system"][-1]["text"]
    # The model is given the start of it and told that there was more, and the transcript is still there before it.
    assert told.endswith(passage(cut)) and "the end" not in told and told.count("x" * limit) == 1 and "x" * (limit + 1) not in told
    assert "Person: show me the log\n\nAssistant: Here is the log." in told


def test_an_items_side_chat_takes_highlighted_text_as_the_projects_does(bedrock):
    api = Api()
    bedrock.answers["main"] = [[{"text": "It adds the game in `src/game.js`."}]]
    api.assistant_send("demo", "what does this item change?", "7")
    finish(api, "7")
    before = parent_state(api, "7")

    side = api.assistant_side_open("demo", "7", "src/game.js")
    assert side["quote"] == "src/game.js" and side["parent"] == before[0]["id"]
    bedrock.answers["side"] = [[{"text": "The file the game is in."}]]
    api.assistant_side_send("demo", side["id"], "what is that?", "7")
    assert said(finish_side(api, side, "7"))[-1] == ("text", "The file the game is in.")
    told = bedrock.requests["side"][0]["system"][-1]["text"]
    assert "Item: 7" in told and "Assistant: It adds the game in `src/game.js`." in told and told.endswith(passage("src/game.js"))
    assert parent_state(api, "7") == before
    # The project's own chat has no side chat from this, and so no passage.
    assert api._assistant_chat("demo").side is None
