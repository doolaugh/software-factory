"""New chat: the Assistant's conversation and its screenshots go into the local history
(desktop/chat_history.py) instead of being deleted. The model is scripted and nothing leaves the machine."""

import base64
import json
import time
from pathlib import Path

import pytest

from desktop import assistant_api
from desktop.assistant_api import AssistantApi
from desktop.chat_history import LocalHistory

PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
PNG = base64.b64decode(PNG_BASE64)
NO_USAGE = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}


class Api(AssistantApi):
    """The assistant with a scripted model: each turn is the next entry of `script`, and costs 100 tokens in, 5 out."""

    def __init__(self, script=()):
        self.settings, self.script, self.sent = {"region": "us-west-2"}, list(script), []

    def _config(self):
        return self.settings

    def _assistant_project(self, project_id):
        return {"id": project_id, "repo_url": "https://github.com/acme/demo", "base_branch": "main"}

    def _assistant_converse(self, model_id, system, messages, on_text, should_stop, on_tool=None, on_usage=None):
        self.sent.append([dict(m) for m in messages])
        content = self.script.pop(0) if self.script else [{"text": "Yes."}]
        for block in content:
            if "text" in block:
                on_text(block["text"])
        on_usage({"inputTokens": 100, "outputTokens": 5})
        return {"role": "assistant", "content": content}, "tool_use" if any("toolUse" in b for b in content) else "end_turn"


@pytest.fixture(autouse=True)
def local_state(tmp_path, monkeypatch):
    monkeypatch.setattr(assistant_api, "WORKSPACES", tmp_path / "workspaces")
    monkeypatch.setattr(assistant_api, "CHATS", tmp_path / "chats")
    monkeypatch.setattr(assistant_api.secrets, "github_token", lambda project=None: "")
    monkeypatch.setattr(AssistantApi, "_assistant_chats", {})
    monkeypatch.setattr(AssistantApi, "_assistant_uncached", set())
    monkeypatch.setattr(AssistantApi, "_assistant_unforced", set())


def say(api, text, item_id="", images=None):
    """Send a message and wait for the answer. Returns the conversation's file as it is on disk afterwards."""
    api.assistant_send("demo", text, item_id, images)
    deadline = time.time() + 20
    while api.assistant_poll("demo", item_id=item_id)["running"]:
        assert time.time() < deadline, "the assistant never finished"
        time.sleep(0.02)
    return json.loads(api._assistant_chat("demo", item_id).path.read_text())


def unnumbered(record):
    """A record without its events' version numbers: they count changes in memory (the end of a run makes one
    after its save) and start again when a conversation is loaded, so they are not part of what is kept."""
    return {**record, "events": [{k: v for k, v in e.items() if k != "v"} for e in record["events"]]}


def kept(conversation_id, item_id=""):
    """An archived conversation as the history gives it back, without those numbers."""
    return unnumbered(history().load("demo", item_id, conversation_id))


def history():
    """The history as a store of its own reads it from the files, so nothing is taken from the chat's memory."""
    return LocalHistory(assistant_api.CHATS)


def shot():
    return {"name": "board.png", "data": PNG_BASE64}


def test_new_chat_archives_the_conversation_and_its_screenshots(tmp_path):
    api = Api([[{"text": "The Done column is empty."}], [{"text": "Yes, a bug."}], [{"text": "It moves one row."}]])
    say(api, "what is wrong with this column?\nIt was fine yesterday.", images=[shot()])
    before = say(api, "is that a bug?")
    chat = api._assistant_chat("demo")
    image_id = before["events"][0]["images"][0]["id"]
    assert chat.path == tmp_path / "chats" / "demo.json" and [f.name for f in chat.images.iterdir()] == [image_id]
    assert history().list("demo") == []

    assert api.assistant_reset("demo") is None

    # One entry, with the conversation's own id and title, and the record is the file as it was.
    [entry] = history().list("demo")
    assert entry == {"id": before["id"], "title": "what is wrong with this column?", "created_at": before["created_at"],
                     "active_at": before["active_at"], "messages": 4, "item_id": ""}
    archived = tmp_path / "chats" / "demo" / "history" / "project" / f"{before['id']}.json"
    record = json.loads(archived.read_text())
    assert unnumbered(record) == unnumbered(before) == kept(before["id"])
    assert [e["type"] for e in record["events"]] == ["user", "text", "user", "text"]
    assert [m["role"] for m in record["messages"]] == ["user", "assistant", "user", "assistant"]
    assert record["messages"][0]["content"][0] == {"image": {"format": "png", "source": {"file": image_id}}}
    assert record["usage"] == {"input_tokens": 200, "output_tokens": 10, "cache_read_tokens": 0, "cache_write_tokens": 0}
    # Its screenshots are in the folder beside it, and gone from where the current conversation keeps its own.
    images = archived.with_suffix(".images")
    assert [(f.name, f.read_bytes()) for f in images.iterdir()] == [(image_id, PNG)]
    assert not chat.path.exists() and not chat.images.exists() and not chat.path.with_suffix(".tmp").exists()
    assert history().scopes() == [("demo", "")]

    # The current conversation is empty.
    opened = api.assistant_open("demo")
    assert opened["events"] == [] and opened["usage"] == NO_USAGE and opened["running"] is False
    assert api._assistant_chat("demo") is not chat and api._assistant_chat("demo").messages == []

    # The next message starts another conversation, and the model is sent nothing of the one put away.
    after = say(api, "how does a piece drop?")
    assert after["id"] != before["id"] and after["title"] == "how does a piece drop?"
    assert api.sent[-1] == [{"role": "user", "content": [{"text": "how does a piece drop?"}]}]
    assert [e["id"] for e in history().list("demo")] == [before["id"]]
    assert json.loads(archived.read_text()) == record and [f.name for f in images.iterdir()] == [image_id]


def test_the_history_is_the_store_under_the_chats_folder_as_it_is_when_asked(tmp_path, monkeypatch):
    api = Api()
    store = api._assistant_history()
    assert isinstance(store, LocalHistory) and store.root == tmp_path / "chats"
    assert api._assistant_history() is store and Api()._assistant_history() is store       # one store, so its summaries are kept
    monkeypatch.setattr(assistant_api, "CHATS", tmp_path / "elsewhere")
    moved = api._assistant_history()
    assert moved is not store and moved.root == tmp_path / "elsewhere"

    # The reset goes through it, and through _assistant_archive, which says what the conversation is kept as.
    saved = say(api, "how does a piece drop?")
    chat = api._assistant_chat("demo")
    assert api._assistant_archive(chat) == saved["id"] and chat.archived
    assert [e["id"] for e in moved.list("demo")] == [saved["id"]] and store.list("demo") == []
    assert (tmp_path / "elsewhere" / "demo" / "history" / "project" / f"{saved['id']}.json").is_file()


def test_a_conversation_in_which_the_person_said_nothing_is_not_archived(tmp_path):
    api = Api()
    # Nothing at all: a new chat of an empty chat leaves no file anywhere.
    api.assistant_reset("demo")
    assert history().list("demo") == [] and not (tmp_path / "chats").exists()

    # Something in it, a file and a folder of screenshots, but no message from the person.
    chat = api._assistant_chat("demo")
    chat.emit("note", text="Filed from this conversation and added to the backlog: #4")
    chat.emit("text", text="Anything else?")
    chat.save()
    chat.images.mkdir()
    (chat.images / "0123456789ab.png").write_bytes(PNG)
    assert chat.path.is_file()

    assert api._assistant_archive(chat) is None
    assert history().list("demo") == [] and history().scopes() == []
    assert not chat.path.exists() and not chat.images.exists()
    assert [p for p in (tmp_path / "chats").rglob("*") if p.is_file()] == []
    assert api.assistant_open("demo")["events"] == [] and api._assistant_chat("demo") is not chat


def test_every_new_chat_adds_a_conversation_to_the_history():
    api = Api()
    first = say(api, "how does a piece drop?")
    api.assistant_reset("demo")
    time.sleep(0.01)
    second = say(api, "why is the build red?")
    api.assistant_reset("demo")

    listed = history().list("demo")
    assert [(e["id"], e["title"]) for e in listed] == [(second["id"], "why is the build red?"), (first["id"], "how does a piece drop?")]
    assert first["id"] != second["id"]
    assert kept(first["id"]) == unnumbered(first) and kept(second["id"]) == unnumbered(second)
    assert api.assistant_open("demo")["events"] == []
    # A third new chat with nothing said since adds nothing.
    api.assistant_reset("demo")
    assert len(history().list("demo")) == 2


def test_an_items_chat_is_archived_under_that_item_only(tmp_path):
    api = Api()
    project = say(api, "what is on the board?")
    other = say(api, "what is left to do here?", item_id="8")
    about = say(api, "what changed in this pull request?", item_id="7", images=[shot()])
    chat = api._assistant_chat("demo", "7")
    assert chat.path == tmp_path / "chats" / "demo" / "items" / "7.json"

    api.assistant_reset("demo", "7")

    [entry] = history().list("demo", "7")
    assert (entry["id"], entry["title"], entry["item_id"]) == (about["id"], "what changed in this pull request?", "7")
    assert history().list("demo") == [] and history().list("demo", "8") == [] and history().scopes() == [("demo", "7")]
    folder = tmp_path / "chats" / "demo" / "history" / "items" / "7"
    assert (folder / f"{about['id']}.json").is_file() and kept(about["id"], "7") == unnumbered(about)
    assert [f.read_bytes() for f in (folder / f"{about['id']}.images").iterdir()] == [PNG]
    assert not (tmp_path / "chats" / "demo" / "history" / "project").exists()
    assert not chat.path.exists() and not chat.images.exists()

    # That item's chat is empty; the project's and the other item's carry on as they were.
    assert api.assistant_open("demo", "7")["events"] == []
    assert [e["type"] for e in api.assistant_open("demo")["events"]] == ["user", "text"]
    assert [e["type"] for e in api.assistant_open("demo", "8")["events"]] == ["user", "text"]
    assert json.loads(api._assistant_chat("demo").path.read_text()) == project
    assert json.loads(api._assistant_chat("demo", "8").path.read_text()) == other

    # The project's own goes under the project.
    api.assistant_reset("demo")
    assert [e["id"] for e in history().list("demo")] == [project["id"]] and len(history().list("demo", "7")) == 1
    assert history().scopes() == [("demo", ""), ("demo", "7")]


def test_a_background_command_is_stopped_by_the_new_chat(tmp_path):
    (tmp_path / "workspaces" / "demo" / ".git").mkdir(parents=True)        # run_command only asks that something is checked out
    command = {"toolUse": {"toolUseId": "t-1", "name": "run_command", "input": {"command": "echo serving; sleep 60", "background": True}}}
    api = Api([[command], [{"text": "Up."}]])
    chat = api._assistant_chat("demo")
    chat.allow_all = True
    saved = say(api, "start it")
    started = next(e for e in saved["events"] if e["type"] == "tool")
    assert started["state"] == "done" and "Started as p1" in started["output"] and "serving" in started["output"]
    proc = chat.procs["p1"]["proc"]
    assert proc.poll() is None

    api.assistant_reset("demo")
    proc.wait(timeout=5)
    assert proc.poll() is not None
    assert api.assistant_open("demo")["events"] == []
    assert [e["id"] for e in history().list("demo")] == [saved["id"]]


def test_a_save_that_arrives_after_the_new_chat_does_not_bring_the_conversation_back():
    api = Api()
    before = say(api, "how does a piece drop?")
    chat = api._assistant_chat("demo")
    assert chat.archived is False
    api.assistant_reset("demo")
    assert chat.archived is True

    # What the end of a run does, had it outlived the reset's wait: nothing reaches the disk.
    chat.emit("note", text="Stopped.")
    chat._repair()
    chat.save()
    assert not chat.path.exists() and not chat.path.with_suffix(".tmp").exists()
    assert kept(before["id"]) == unnumbered(before)

    # Not with a new conversation in its place either: that one is what the file holds.
    after = say(api, "why is the build red?")
    chat.save()
    assert json.loads(api._assistant_chat("demo").path.read_text()) == after and after["id"] != before["id"]
    AssistantApi._assistant_chats.clear()           # as after a restart
    assert [e.get("text") for e in api.assistant_open("demo")["events"]] == ["why is the build red?", "Yes."]


def test_the_new_chat_dialog_says_the_conversation_is_saved():
    script = (Path(__file__).parent.parent / "desktop" / "ui" / "assistant.js").read_text()
    dialog = next(line for line in script.splitlines() if 'title: "Start a new chat?"' in line)
    assert ('body: "The conversation is saved to History on this Mac, and anything the assistant left running is stopped. '
            'The local checkout stays."') in dialog
    assert 'ok: "New chat"' in dialog and "clears the conversation" not in script
