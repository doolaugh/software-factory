"""New chat: the Assistant's conversation and its screenshots go into the local history
(desktop/chat_history.py) instead of being deleted, and the History view's calls list, search, rename
and delete what is there. The model is scripted and nothing leaves the machine."""

import base64
import json
import threading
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


# ---- the History view's calls: list, search, rename, delete one, clear all ------------------------------------------

def archive(api, text, item_id="", images=None):
    """A conversation that is over: one message and its answer, then "New chat". Returns it as it was saved."""
    saved = say(api, text, item_id, images)
    api.assistant_reset("demo", item_id)
    time.sleep(0.01)        # the next one is newer
    return saved


def on_disk(tmp_path):
    """Every file under the chat's state directory with what it holds, and every folder."""
    root = tmp_path / "chats"
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


def ids(answer):
    return [c["id"] for c in answer["conversations"]]


def folder(tmp_path, item_id=""):
    history = tmp_path / "chats" / "demo" / "history"
    return history / "items" / item_id if item_id else history / "project"


def test_the_history_lists_the_archived_conversations_newest_first():
    api = Api()
    assert api.assistant_history("demo") == {"conversations": []}
    first = archive(api, "how does a piece drop?")
    second = say(api, "why is the build red?")
    second = say(api, "and since when?")
    api.assistant_reset("demo")
    third = archive(api, "what is on the board?")
    current = say(api, "still talking about this one")

    listed = api.assistant_history("demo")
    assert list(listed) == ["conversations"]
    assert listed["conversations"] == [
        {"id": c["id"], "title": title, "created_at": c["created_at"], "active_at": c["active_at"], "messages": said, "item_id": ""}
        for c, title, said in [(third, "what is on the board?", 2), (second, "why is the build red?", 4), (first, "how does a piece drop?", 2)]]
    assert listed["conversations"] == history().list("demo")
    # The current conversation is not in it, and asking leaves it as it is.
    assert current["id"] not in ids(listed)
    assert json.loads(api._assistant_chat("demo").path.read_text()) == current


def test_search_finds_a_conversation_by_its_title_and_by_what_either_side_said():
    api = Api([[{"text": "It falls one row each tick until it lands on the Stack."}], [{"text": "The linter failed."}]])
    drop = archive(api, "how does a piece drop?\nI mean in the Tetris board.")
    build = archive(api, "why is the build red?")

    # A word of the title, of the person's message past the title, and of the assistant's answer; in any case.
    for query, found in [("PIECE", drop), ("tetris", drop), ("stack", drop), ("LINTER", build), ("Build", build)]:
        [match] = api.assistant_history_search("demo", query)["conversations"]
        summary = next(c for c in api.assistant_history("demo")["conversations"] if c["id"] == found["id"])
        assert {k: v for k, v in match.items() if k != "excerpt"} == summary, query
        assert query.casefold() in match["excerpt"].casefold(), query
    [match] = api.assistant_history_search("demo", "stack")["conversations"]
    assert match["excerpt"] == "It falls one row each tick until it lands on the Stack."
    # Every word must be there; each may be in a different message.
    assert ids(api.assistant_history_search("demo", "tetris tick")) == [drop["id"]]
    assert api.assistant_history_search("demo", "tetris linter") == {"conversations": []}
    assert api.assistant_history_search("demo", "nowhere") == {"conversations": []}
    # Both, newest first.
    assert ids(api.assistant_history_search("demo", "the")) == [build["id"], drop["id"]]

    # No query is the list, each with an empty excerpt.
    listed = api.assistant_history("demo")["conversations"]
    for query in ("", "   ", None):
        assert api.assistant_history_search("demo", query) == {"conversations": [{**c, "excerpt": ""} for c in listed]}


def test_rename_changes_the_title_and_nothing_else(tmp_path):
    api = Api()
    first = archive(api, "how does a piece drop?", images=[shot()])
    second = archive(api, "why is the build red?")
    path = folder(tmp_path) / f"{first['id']}.json"
    image = [(f.name, f.read_bytes()) for f in path.with_suffix(".images").iterdir()]
    before = api.assistant_history("demo")["conversations"]
    assert [c["id"] for c in before] == [second["id"], first["id"]]

    # Whitespace is collapsed and trimmed. The summary comes back, the same but for the title.
    renamed = api.assistant_history_rename("demo", first["id"], "  Gravity   in the\n Tetris board ")
    assert renamed == {**before[1], "title": "Gravity in the Tetris board"}

    # The older conversation is still the second of the list, and search finds it by the new title only.
    assert api.assistant_history("demo")["conversations"] == [before[0], renamed]
    [match] = api.assistant_history_search("demo", "gravity")["conversations"]
    assert (match["id"], match["title"], match["excerpt"]) == (first["id"], "Gravity in the Tetris board", "how does a piece drop?")
    assert ids(api.assistant_history_search("demo", "piece")) == [first["id"]]       # still what the person said
    # The record is as it was but for the title, and so are its screenshots.
    assert kept(first["id"]) == {**unnumbered(first), "title": "Gravity in the Tetris board"}
    assert [(f.name, f.read_bytes()) for f in path.with_suffix(".images").iterdir()] == image
    assert kept(second["id"]) == unnumbered(second)

    # The longest title there is, and what is refused: nothing, nothing but spaces, one character more, not text.
    assert api.assistant_history_rename("demo", first["id"], "t" * 120)["title"] == "t" * 120
    unchanged = on_disk(tmp_path)
    for title in ("", " \n\t ", "t" * 121, None, 7):
        with pytest.raises(ValueError, match="Give the conversation a title."):
            api.assistant_history_rename("demo", first["id"], title)
    # A conversation that is not there (any more) is not made by renaming it.
    with pytest.raises(ValueError, match="That conversation is no longer in the history."):
        api.assistant_history_rename("demo", "0" * 32, "Gravity")
    assert on_disk(tmp_path) == unchanged


def test_delete_removes_the_conversation_and_its_screenshots_from_disk(tmp_path):
    api = Api()
    first = archive(api, "how does a piece drop?", images=[shot()])
    second = archive(api, "why is the build red?", images=[shot()])
    current = say(api, "what is on the board?", images=[shot()])
    path = folder(tmp_path) / f"{first['id']}.json"
    assert path.is_file() and path.with_suffix(".images").is_dir()

    assert api.assistant_history_delete("demo", first["id"]) is None

    assert not path.exists() and not path.with_suffix(".images").exists()
    assert sorted(p.name for p in folder(tmp_path).iterdir()) == [f"{second['id']}.images", f"{second['id']}.json"]
    assert ids(api.assistant_history("demo")) == [second["id"]]
    assert api.assistant_history_search("demo", "piece") == {"conversations": []}
    # The current conversation and its screenshots are not part of the history, and stay.
    chat = api._assistant_chat("demo")
    assert json.loads(chat.path.read_text()) == current and len(list(chat.images.iterdir())) == 1

    # Deleted already, or never there. The current conversation's id is not in the history either.
    unchanged = on_disk(tmp_path)
    for conversation_id in (first["id"], "0" * 32, current["id"]):
        with pytest.raises(ValueError, match="That conversation is no longer in the history."):
            api.assistant_history_delete("demo", conversation_id)
    assert on_disk(tmp_path) == unchanged


def test_clear_removes_every_archived_conversation_and_says_how_many(tmp_path):
    api = Api()
    assert api.assistant_history_clear("demo") == {"deleted": 0}
    for text in ("how does a piece drop?", "why is the build red?", "what is on the board?"):
        archive(api, text, images=[shot()])
    current = say(api, "and this one stays", images=[shot()])
    assert len(list(folder(tmp_path).iterdir())) == 6

    assert api.assistant_history_clear("demo") == {"deleted": 3}

    assert list(folder(tmp_path).iterdir()) == []
    assert api.assistant_history("demo") == {"conversations": []} and history().scopes() == []
    chat = api._assistant_chat("demo")
    assert json.loads(chat.path.read_text()) == current and len(list(chat.images.iterdir())) == 1
    assert api.assistant_history_clear("demo") == {"deleted": 0}


def test_each_call_sees_and_changes_only_the_conversations_of_the_chat_it_is_made_for(tmp_path):
    api = Api()
    project = [archive(api, "what is on the board?"), archive(api, "is the board sorted?", images=[shot()])]
    one = [archive(api, "why is this on the board?", "1", images=[shot()]), archive(api, "who put it on the board?", "1")]
    two = [archive(api, "is this off the board yet?", "2", images=[shot()])]
    kept_as = {"": project, "1": one, "2": two}

    def listed():
        return {item_id: ids(api.assistant_history("demo", item_id)) for item_id in kept_as}

    # The list and the search: a project's never has an item's conversations, nor an item's another's.
    everything = {item_id: [c["id"] for c in reversed(saved)] for item_id, saved in kept_as.items()}
    assert listed() == everything
    for item_id in kept_as:
        found = api.assistant_history_search("demo", "BOARD", item_id)["conversations"]
        assert [c["id"] for c in found] == everything[item_id]
        assert {c["item_id"] for c in found + api.assistant_history("demo", item_id)["conversations"]} == {item_id}
    assert ids(api.assistant_history("demo", 1)) == everything["1"]        # the item's number, as the board has it

    # Rename and delete: a conversation is only there for the chat it was archived from.
    unchanged = on_disk(tmp_path)
    for item_id, saved in kept_as.items():
        for other in kept_as:
            if other != item_id:
                with pytest.raises(ValueError, match="That conversation is no longer in the history."):
                    api.assistant_history_rename("demo", saved[0]["id"], "Mine now", other)
                with pytest.raises(ValueError, match="That conversation is no longer in the history."):
                    api.assistant_history_delete("demo", saved[0]["id"], other)
    assert on_disk(tmp_path) == unchanged

    renamed = api.assistant_history_rename("demo", one[0]["id"], "The first item", "1")
    assert (renamed["title"], renamed["item_id"]) == ("The first item", "1")
    assert ids(api.assistant_history_search("demo", "first item", "1")) == [one[0]["id"]]
    assert api.assistant_history_search("demo", "first item") == api.assistant_history_search("demo", "first item", "2") == {"conversations": []}
    changed = on_disk(tmp_path)
    assert {name for name in changed if changed[name] != unchanged.get(name)} == {f"demo/history/items/1/{one[0]['id']}.json"}
    assert listed() == everything

    api.assistant_history_delete("demo", one[0]["id"], "1")
    assert not (folder(tmp_path, "1") / f"{one[0]['id']}.json").exists() and not (folder(tmp_path, "1") / f"{one[0]['id']}.images").exists()
    assert listed() == {**everything, "1": [one[1]["id"]]}

    # Clear: the project's chat clears the project's history and no item's; an item's chat clears its own.
    assert api.assistant_history_clear("demo") == {"deleted": 2}
    assert listed() == {"": [], "1": [one[1]["id"]], "2": [two[0]["id"]]}
    assert list(folder(tmp_path).iterdir()) == [] and (folder(tmp_path, "2") / f"{two[0]['id']}.images").is_dir()
    assert api.assistant_history_clear("demo", "2") == {"deleted": 1}
    assert listed() == {"": [], "1": [one[1]["id"]], "2": []}
    assert kept(one[1]["id"], "1") == unnumbered(one[1]) and history().scopes() == [("demo", "1")]


BAD_PROJECTS = ("", None, "Demo", "../demo", "demo/history", "d" * 41)
BAD_ITEMS = ("../1", "1/2", ".", "-1", "i" * 61)
BAD_CONVERSATIONS = ("", None, 7, "abc", "0" * 31, "0" * 33, "G" * 32, "A" * 32, "../" + "0" * 29, "0" * 32 + ".json")


def test_an_id_that_is_not_one_is_refused_and_nothing_on_disk_changes(tmp_path):
    api = Api()
    saved = archive(api, "how does a piece drop?", images=[shot()])
    about = archive(api, "what changed in this pull request?", "7", images=[shot()])
    AssistantApi._assistant_chats.clear()
    unchanged = on_disk(tmp_path)

    def calls(project_id, item_id, conversation_id):
        return [lambda: api.assistant_history(project_id, item_id),
                lambda: api.assistant_history_search(project_id, "piece", item_id),
                lambda: api.assistant_history_rename(project_id, conversation_id, "Gravity", item_id),
                lambda: api.assistant_history_delete(project_id, conversation_id, item_id),
                lambda: api.assistant_history_clear(project_id, item_id)]

    for project_id in BAD_PROJECTS:
        for call in calls(project_id, "", saved["id"]) + calls(project_id, "7", about["id"]):
            with pytest.raises(ValueError, match="Unknown project."):
                call()
    for item_id in BAD_ITEMS:
        for call in calls("demo", item_id, about["id"]):
            with pytest.raises(ValueError, match="Unknown item."):
                call()
    for conversation_id in BAD_CONVERSATIONS:
        for item_id in ("", "7"):
            for call in calls("demo", item_id, conversation_id)[2:4]:
                with pytest.raises(ValueError, match="Unknown conversation."):
                    call()
    # A bad id is refused before the title is looked at, and a bad title before the conversation is.
    with pytest.raises(ValueError, match="Unknown conversation."):
        api.assistant_history_rename("demo", "nope", "")
    with pytest.raises(ValueError, match="Give the conversation a title."):
        api.assistant_history_rename("demo", "0" * 32, "")

    assert on_disk(tmp_path) == unchanged
    assert AssistantApi._assistant_chats == {}          # and no chat was opened to find that out
    assert ids(api.assistant_history("demo")) == [saved["id"]] and ids(api.assistant_history("demo", "7")) == [about["id"]]


def test_the_history_is_read_and_changed_while_the_chat_is_busy(monkeypatch):
    api = Api()
    first = archive(api, "how does a piece drop?", images=[shot()])
    second = archive(api, "why is the build red?")
    third = archive(api, "what is on the board?")
    about = archive(api, "what changed in this pull request?", "7")
    current = say(api, "still talking about this one")
    chat = api._assistant_chat("demo")

    def no_chat(*args, **kwargs):
        raise AssertionError("a history call made a Chat")
    monkeypatch.setattr(assistant_api, "Chat", no_chat)

    # Another thread holds what an answer in progress and a "New chat" hold: the conversation's lock and the chats' lock.
    held, release = threading.Event(), threading.Event()

    def hold():
        with AssistantApi._assistant_lock, chat.lock:
            held.set()
            release.wait(30)
    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert held.wait(5)

    answers = {}

    def ask():
        answers["list"] = api.assistant_history("demo")
        answers["search"] = api.assistant_history_search("demo", "PIECE")
        answers["item"] = api.assistant_history("demo", "7")                 # a chat nobody has opened: none is made for it
        answers["item search"] = api.assistant_history_search("demo", "pull request", "7")
        answers["rename"] = api.assistant_history_rename("demo", second["id"], "The red build")
        answers["delete"] = api.assistant_history_delete("demo", third["id"])
        answers["clear"] = api.assistant_history_clear("demo")
    asking = threading.Thread(target=ask, daemon=True)
    try:
        asking.start()
        asking.join(10)
        waited = asking.is_alive()
    finally:
        release.set()
        holder.join(5)
        asking.join(5)
    assert not waited, f"a history call waited for the chat's locks, after {sorted(answers)}"

    assert ids(answers["list"]) == [third["id"], second["id"], first["id"]]
    assert [(c["id"], c["excerpt"]) for c in answers["search"]["conversations"]] == [(first["id"], "how does a piece drop?")]
    assert ids(answers["item"]) == ids(answers["item search"]) == [about["id"]]
    assert answers["rename"]["title"] == "The red build" and answers["delete"] is None and answers["clear"] == {"deleted": 2}
    # The current conversation was not touched, and no chat was opened for the item.
    assert list(AssistantApi._assistant_chats) == ["demo"] and AssistantApi._assistant_chats["demo"] is chat
    assert json.loads(chat.path.read_text()) == current and chat.archived is False
    assert api.assistant_history("demo") == {"conversations": []} and ids(api.assistant_history("demo", "7")) == [about["id"]]
