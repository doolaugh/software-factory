"""New chat: the Assistant's conversation and its screenshots go into the local history
(desktop/chat_history.py) instead of being deleted, and the History view's calls list, search, rename
and delete what is there, and reopen one as the current conversation. The model is scripted and nothing
leaves the machine."""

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


def say(api, text, item_id="", images=None, project="demo"):
    """Send a message and wait for the answer. Returns the conversation's file as it is on disk afterwards."""
    api.assistant_send(project, text, item_id, images)
    deadline = time.time() + 20
    while api.assistant_poll(project, item_id=item_id)["running"]:
        assert time.time() < deadline, "the assistant never finished"
        time.sleep(0.02)
    return json.loads(api._assistant_chat(project, item_id).path.read_text())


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

def archive(api, text, item_id="", images=None, project="demo"):
    """A conversation that is over: one message and its answer, then "New chat". Returns it as it was saved."""
    saved = say(api, text, item_id, images, project)
    api.assistant_reset(project, item_id)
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

    # The list: a project's never has an item's conversations, nor an item's another's. Nor does an item's
    # search; the project's is the one that also looks through its items' (tested below).
    everything = {item_id: [c["id"] for c in reversed(saved)] for item_id, saved in kept_as.items()}
    assert listed() == everything
    for item_id in kept_as:
        assert {c["item_id"] for c in api.assistant_history("demo", item_id)["conversations"]} == {item_id}
    for item_id in ("1", "2"):
        found = api.assistant_history_search("demo", "BOARD", item_id)["conversations"]
        assert [c["id"] for c in found] == everything[item_id] and {c["item_id"] for c in found} == {item_id}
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
    assert api.assistant_history_search("demo", "first item", "2") == {"conversations": []}
    assert [(c["id"], c["item_id"]) for c in api.assistant_history_search("demo", "first item")["conversations"]] == [(one[0]["id"], "1")]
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


def test_a_search_from_the_projects_chat_also_finds_its_items_conversations_each_with_its_item():
    api = Api([[{"text": "It is sorted by rank."}], [{"text": "The agent moved the redirect into the session."}],
               [{"text": "It waits for the review of the redirect."}], [{"text": "Nothing in this one is about that."}]])
    own = archive(api, "is the board sorted?")
    seven = archive(api, "what did the agent change?", "7")
    twelve = archive(api, "why is this still on the board?", "PROJ-12")
    other = archive(api, "is the redirect on the board?", "7", project="other")     # another project's item

    def found(query, item_id="", project="demo"):
        return [(c["id"], c["item_id"]) for c in api.assistant_history_search(project, query, item_id)["conversations"]]

    # By what was said in an item's chat, and by its title: each result says whose it is, "" for the project's own.
    assert found("session") == [(seven["id"], "7")]
    assert found("REDIRECT") == [(twelve["id"], "PROJ-12"), (seven["id"], "7")]                  # newest first, whoever's
    assert found("board") == [(twelve["id"], "PROJ-12"), (own["id"], "")]
    assert found("redirect", project="other") == [(other["id"], "7")] and other["id"] not in dict(found("redirect"))
    # An item's result is that item's summary, as its own chat lists it, with the excerpt of where.
    [match] = api.assistant_history_search("demo", "session")["conversations"]
    assert {k: v for k, v in match.items() if k != "excerpt"} == api.assistant_history("demo", "7")["conversations"][0]
    assert match["excerpt"] == "The agent moved the redirect into the session."

    # The project's list has none of them, and neither has a search for nothing.
    listed = api.assistant_history("demo")["conversations"]
    assert [(c["id"], c["item_id"]) for c in listed] == [(own["id"], "")]
    for query in ("", "   ", None):
        assert api.assistant_history_search("demo", query) == {"conversations": [{**c, "excerpt": ""} for c in listed]}

    # From an item's chat: that item's only, nothing of the project's or of another item's.
    assert found("redirect", "7") == [(seven["id"], "7")] and found("redirect", "PROJ-12") == [(twelve["id"], "PROJ-12")]
    assert found("board", "7") == found("sorted", "7") == found("review", "7") == []
    assert found("redirect", "8") == []
    assert [(c["id"], c["item_id"]) for c in api.assistant_history_search("demo", "", "7")["conversations"]] == [(seven["id"], "7")]

    # What a project's search found is renamed, deleted and reopened with the item it names, in that item's chat.
    assert api.assistant_history_rename("demo", seven["id"], "The session fix", "7")["item_id"] == "7"
    assert found("session fix") == [(seven["id"], "7")]
    current = say(api, "the project's own conversation")
    api.assistant_history_open("demo", seven["id"], "7")
    assert api._assistant_chat("demo", "7").id == seven["id"] and found("session") == []       # current there, so not in the history
    assert json.loads(api._assistant_chat("demo").path.read_text()) == current
    assert [c["id"] for c in api.assistant_history("demo")["conversations"]] == [own["id"]]
    api.assistant_history_delete("demo", twelve["id"], "PROJ-12")
    assert found("board") == [(own["id"], "")]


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
                lambda: api.assistant_history_open(project_id, conversation_id, item_id),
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
            for call in calls("demo", item_id, conversation_id)[2:5]:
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


# ---- reopening: an archived conversation becomes the current one, and the current one goes into the history ---------

STILL_ANSWERING = "The assistant is still answering. Stop it or wait, then open the other conversation."
WAITING_FOR_APPROVAL = "A command is waiting for your approval. Answer it first, then open the other conversation."
GONE = "That conversation is no longer in the history."


def shown(events):
    """Events without their version numbers, which start again when a conversation is loaded."""
    return [{k: v for k, v in e.items() if k != "v"} for e in events]


def test_opening_a_past_conversation_makes_it_current_and_archives_the_one_that_was(tmp_path):
    api = Api([[{"text": "The Done column is empty."}], [{"text": "It moves one row."}], [{"text": "Since Tuesday."}]])
    a = archive(api, "what is wrong with this column?", images=[shot()])
    b = say(api, "how does a piece drop?", images=[shot()])
    a_image, b_image = a["events"][0]["images"][0]["id"], b["events"][0]["images"][0]["id"]
    api._assistant_chat("demo").allow_all = True
    assert ids(api.assistant_history("demo")) == [a["id"]]

    opened = api.assistant_history_open("demo", a["id"])

    # What assistant_open returns, and it is A: every event, its token count, its screenshot.
    assert opened == api.assistant_open("demo")
    assert shown(opened["events"]) == shown(a["events"]) and [e["type"] for e in opened["events"]] == ["user", "text"]
    assert opened["usage"] == a["usage"] and opened["running"] is False
    assert api.assistant_image("demo", a_image) == f"data:image/png;base64,{PNG_BASE64}"
    with pytest.raises(ValueError, match="That screenshot is no longer on this Mac."):
        api.assistant_image("demo", b_image)
    chat = api._assistant_chat("demo")
    assert (chat.id, chat.title, chat.created_at, chat.active_at) == (a["id"], a["title"], a["created_at"], a["active_at"])
    assert chat.allow_all is False                  # "run everything in this chat" was said in B, and starts off again
    assert unnumbered(json.loads(chat.path.read_text())) == unnumbered(a) and not chat.path.with_suffix(".tmp").exists()

    # B is in the history with its screenshot, and A is no longer there: it is in one place at a time.
    assert ids(api.assistant_history("demo")) == [b["id"]] and kept(b["id"]) == unnumbered(b)
    assert sorted(p.name for p in folder(tmp_path).iterdir()) == [f"{b['id']}.images", f"{b['id']}.json"]
    assert [(f.name, f.read_bytes()) for f in (folder(tmp_path) / f"{b['id']}.images").iterdir()] == [(b_image, PNG)]
    assert [f.name for f in chat.images.iterdir()] == [a_image]

    # The next message continues A: the model is sent what was said in it, then the new message, and nothing of B.
    time.sleep(0.01)
    after = say(api, "since when?")
    assert api.sent[-1] == [
        {"role": "user", "content": [{"image": {"format": "png", "source": {"bytes": PNG}}}, {"text": "what is wrong with this column?"}]},
        {"role": "assistant", "content": [{"text": "The Done column is empty."}]},
        {"role": "user", "content": [{"text": "since when?"}]}]
    assert after["messages"][:2] == a["messages"] and "piece" not in json.dumps(after)
    assert (after["id"], after["title"], after["created_at"]) == (a["id"], a["title"], a["created_at"])
    assert after["active_at"] > a["active_at"]

    # Archived again, it is back under the id, the title and the start it had, as the newest of the list.
    api.assistant_reset("demo")
    listed = api.assistant_history("demo")["conversations"]
    assert listed[0] == {"id": a["id"], "title": "what is wrong with this column?", "created_at": a["created_at"],
                         "active_at": after["active_at"], "messages": 4, "item_id": ""}
    assert [c["id"] for c in listed] == [a["id"], b["id"]] and kept(a["id"]) == unnumbered(after)
    assert [f.name for f in (folder(tmp_path) / f"{a['id']}.images").iterdir()] == [a_image]
    assert api.assistant_open("demo")["events"] == []


class Held(Api):
    """A model that does not answer while `hold` is set, and says in `asked` that it was called."""

    def __init__(self, script=()):
        super().__init__(script)
        self.hold, self.asked, self.go = False, threading.Event(), threading.Event()

    def _assistant_converse(self, *args, **kwargs):
        if self.hold:
            self.asked.set()
            assert self.go.wait(20), "the answer was never let go"
        return super()._assistant_converse(*args, **kwargs)


def finish(api, item_id=""):
    deadline = time.time() + 20
    while api.assistant_poll("demo", item_id=item_id)["running"]:
        assert time.time() < deadline, "the assistant never finished"
        time.sleep(0.02)


def test_opening_is_refused_while_the_assistant_is_answering_and_nothing_changes(tmp_path):
    api = Held()
    a = archive(api, "how does a piece drop?", images=[shot()])
    b = say(api, "why is the build red?")
    chat = api._assistant_chat("demo")
    api.hold = True
    api.assistant_send("demo", "and since when?")
    assert api.asked.wait(5) and chat.running
    unchanged = on_disk(tmp_path)

    try:
        with pytest.raises(RuntimeError) as refused:
            api.assistant_history_open("demo", a["id"])
        assert str(refused.value) == STILL_ANSWERING

        # The answer is not stopped, as "New chat" would stop it, and neither the current file nor the history moved.
        assert on_disk(tmp_path) == unchanged
        assert api._assistant_chat("demo") is chat and chat.running and not chat.stop and not chat.archived
        assert ids(api.assistant_history("demo")) == [a["id"]]
    finally:
        api.go.set()
    finish(api)
    current = json.loads(chat.path.read_text())
    assert current["id"] == b["id"] and [e.get("text") for e in current["events"]] == ["why is the build red?", "Yes.", "and since when?", "Yes."]

    # Once it has answered, the other conversation opens.
    assert shown(api.assistant_history_open("demo", a["id"])["events"]) == shown(a["events"])
    assert ids(api.assistant_history("demo")) == [b["id"]]


def test_opening_is_refused_while_a_command_waits_for_approval_and_nothing_changes(tmp_path):
    (tmp_path / "workspaces" / "demo" / ".git").mkdir(parents=True)        # run_command only asks that something is checked out
    command = {"toolUse": {"toolUseId": "t-1", "name": "run_command", "input": {"command": "echo hello"}}}
    api = Api([[{"text": "One row each tick."}], [command], [{"text": "Not run."}]])
    a = archive(api, "how does a piece drop?", images=[shot()])
    api.assistant_send("demo", "say hello")
    chat = api._assistant_chat("demo")
    deadline, cards = time.time() + 20, []
    while not cards:
        assert time.time() < deadline, "the command never asked for approval"
        time.sleep(0.02)
        cards = [e for e in api.assistant_poll("demo")["events"] if e["type"] == "tool" and e["state"] == "pending"]
    [card] = cards
    unchanged = on_disk(tmp_path)

    with pytest.raises(RuntimeError) as refused:
        api.assistant_history_open("demo", a["id"])
    assert str(refused.value) == WAITING_FOR_APPROVAL       # the reason it gives is the approval, not the answer around it

    # The card still waits for its answer, and nothing on disk moved.
    assert on_disk(tmp_path) == unchanged
    assert api._assistant_chat("demo") is chat and list(chat.waiting) == [card["id"]] and not chat.stop and not chat.archived
    assert ids(api.assistant_history("demo")) == [a["id"]]

    # Answered, the conversation ends its turn and the other one opens; this one goes into the history.
    api.assistant_approve("demo", card["id"], "deny")
    finish(api)
    b = json.loads(chat.path.read_text())
    assert shown(api.assistant_history_open("demo", a["id"])["events"]) == shown(a["events"])
    assert ids(api.assistant_history("demo")) == [b["id"]] and kept(b["id"]) == unnumbered(b)


def test_opening_from_a_chat_in_which_nothing_was_said_archives_nothing(tmp_path):
    api = Api()
    a = archive(api, "how does a piece drop?", images=[shot()])
    image_id = a["events"][0]["images"][0]["id"]

    # The current conversation is the empty one "New chat" left: nothing is on disk for it.
    opened = api.assistant_history_open("demo", a["id"])
    assert shown(opened["events"]) == shown(a["events"])
    assert api.assistant_history("demo") == {"conversations": []} and history().scopes() == []
    files = {name for name, data in on_disk(tmp_path).items() if data is not None}
    assert files == {"demo.json", f"demo.images/{image_id}"}

    # Put away and opened from a conversation that has something in it, but nothing the person said.
    api.assistant_reset("demo")
    chat = api._assistant_chat("demo")
    chat.emit("note", text="Filed from this conversation and added to the backlog: #4")
    chat.save()
    chat.images.mkdir()
    (chat.images / "0123456789ab.png").write_bytes(b"not of this conversation")
    opened = api.assistant_history_open("demo", a["id"])
    assert shown(opened["events"]) == shown(a["events"]) and chat.archived
    assert api.assistant_history("demo") == {"conversations": []}
    assert {name for name, data in on_disk(tmp_path).items() if data is not None} == files
    assert api.assistant_image("demo", image_id) == f"data:image/png;base64,{PNG_BASE64}"


def test_an_unknown_conversation_leaves_the_current_one_in_place(tmp_path):
    api = Api()
    a = archive(api, "how does a piece drop?", images=[shot()])
    gone = archive(api, "what is on the board?")
    b = say(api, "why is the build red?", images=[shot()])
    api.assistant_history_delete("demo", gone["id"])
    chat = api._assistant_chat("demo")
    chat.allow_all = True
    unchanged = on_disk(tmp_path)

    # Never there, deleted since the list was shown, and the current conversation itself, which is not in the history.
    for conversation_id in ("0" * 32, gone["id"], b["id"]):
        with pytest.raises(ValueError) as refused:
            api.assistant_history_open("demo", conversation_id)
        assert str(refused.value) == GONE
    with pytest.raises(ValueError, match="Unknown conversation."):
        api.assistant_history_open("demo", "nope")

    assert on_disk(tmp_path) == unchanged
    assert api._assistant_chat("demo") is chat and not chat.archived and chat.allow_all
    assert shown(api.assistant_open("demo")["events"]) == shown(b["events"])
    assert ids(api.assistant_history("demo")) == [a["id"]]


def test_an_items_conversation_reopens_in_that_items_chat_and_in_no_other(tmp_path):
    api = Api()
    board = archive(api, "what is on the board?")
    one = archive(api, "why is this on the board?", "1", images=[shot()])
    project = say(api, "is the board sorted?")
    two = say(api, "is this off the board yet?", "2")
    image_id = one["events"][0]["images"][0]["id"]
    unchanged = on_disk(tmp_path)

    # Item 1's conversation is not in the project's history or item 2's, nor the project's in item 1's.
    for conversation_id, item_id in [(one["id"], ""), (one["id"], "2"), (board["id"], "1"), (board["id"], "2")]:
        with pytest.raises(ValueError) as refused:
            api.assistant_history_open("demo", conversation_id, item_id)
        assert str(refused.value) == GONE
    assert on_disk(tmp_path) == unchanged
    assert shown(api.assistant_open("demo")["events"]) == shown(project["events"])
    assert shown(api.assistant_open("demo", "2")["events"]) == shown(two["events"])

    # In item 1's chat it opens, by the item's number as the board has it.
    opened = api.assistant_history_open("demo", one["id"], 1)
    assert opened == api.assistant_open("demo", "1") and shown(opened["events"]) == shown(one["events"])
    chat = api._assistant_chat("demo", "1")
    assert chat.path == tmp_path / "chats" / "demo" / "items" / "1.json" and chat.id == one["id"]
    assert api.assistant_image("demo", image_id, "1") == f"data:image/png;base64,{PNG_BASE64}"
    assert not (folder(tmp_path, "1") / f"{one['id']}.json").exists() and not (folder(tmp_path, "1") / f"{one['id']}.images").exists()
    # Item 1's chat was empty, so nothing joined its history; the project's chat and item 2's are as they were.
    assert api.assistant_history("demo", "1") == {"conversations": []} and ids(api.assistant_history("demo")) == [board["id"]]
    assert json.loads(api._assistant_chat("demo").path.read_text()) == project
    assert json.loads(api._assistant_chat("demo", "2").path.read_text()) == two

    # The next message in item 1's chat continues it, and archiving puts it back under that item.
    after = say(api, "and who put it there?", "1")
    assert [m["role"] for m in api.sent[-1]] == ["user", "assistant", "user"]
    assert api.sent[-1][1:] == [one["messages"][1], {"role": "user", "content": [{"text": "and who put it there?"}]}]
    api.assistant_reset("demo", "1")
    [entry] = api.assistant_history("demo", "1")["conversations"]
    assert (entry["id"], entry["title"], entry["item_id"]) == (one["id"], "why is this on the board?", "1")
    assert entry["active_at"] == after["active_at"] > one["active_at"]

    # And the project's own opens in the project's chat, which puts the project's current one away.
    assert shown(api.assistant_history_open("demo", board["id"])["events"]) == shown(board["events"])
    assert ids(api.assistant_history("demo")) == [project["id"]] and len(api.assistant_history("demo", "1")["conversations"]) == 1


def test_a_background_command_of_the_conversation_that_was_current_is_stopped(tmp_path):
    (tmp_path / "workspaces" / "demo" / ".git").mkdir(parents=True)        # run_command only asks that something is checked out
    command = {"toolUse": {"toolUseId": "t-1", "name": "run_command", "input": {"command": "echo serving; sleep 60", "background": True}}}
    api = Api([[{"text": "One row each tick."}], [command], [{"text": "Up."}]])
    a = archive(api, "how does a piece drop?")
    chat = api._assistant_chat("demo")
    chat.allow_all = True
    b = say(api, "start it")
    proc = chat.procs["p1"]["proc"]
    assert proc.poll() is None

    opened = api.assistant_history_open("demo", a["id"])

    proc.wait(timeout=5)
    assert proc.poll() is not None
    assert shown(opened["events"]) == shown(a["events"])
    assert ids(api.assistant_history("demo")) == [b["id"]] and api._assistant_chat("demo").procs == {}


def test_a_poll_in_the_middle_of_the_swap_does_not_leave_an_empty_conversation_in_place():
    class Polled(Api):
        """The page polls the chat right after the current conversation is archived, before the other one is in place."""
        polls = 0

        def _assistant_archive(self, chat):
            kept_as = super()._assistant_archive(chat)
            if not self.polls:
                self.polls += 1
                assert self.assistant_poll("demo")["events"] == []
            return kept_as

    api = Polled()
    a = archive(api, "how does a piece drop?", images=[shot()])
    b = say(api, "why is the build red?")
    api.polls = 0

    opened = api.assistant_history_open("demo", a["id"])

    assert api.polls == 1 and shown(opened["events"]) == shown(a["events"])
    assert api._assistant_chat("demo").id == a["id"] and ids(api.assistant_history("demo")) == [b["id"]]
    say(api, "and how fast?")
    assert [m["role"] for m in api.sent[-1]] == ["user", "assistant", "user"] and api.sent[-1][1] == a["messages"][1]


# ---- a project removed from the factory: its conversations stay, unless the person has them deleted ------------------

def of_project(files, project):
    """The entries of on_disk() that are one project's: its current conversation and screenshots, and its folder."""
    return {name: data for name, data in files.items() if name.split("/")[0] in (project, f"{project}.json", f"{project}.images")}


def test_forgetting_a_project_deletes_all_of_its_conversations_and_none_of_another_projects(tmp_path):
    (tmp_path / "workspaces" / "demo" / ".git").mkdir(parents=True)        # run_command only asks that something is checked out
    command = {"toolUse": {"toolUseId": "t-1", "name": "run_command", "input": {"command": "echo serving; sleep 60", "background": True}}}
    api = Api([[{"text": "One row each tick."}], [{"text": "The linter failed."}], [{"text": "Two files."}], [{"text": "No."}],
               [command], [{"text": "Up."}]])
    # demo: two archived conversations of the project and one of item 7, a current one for each, and a command left running.
    archive(api, "how does a piece drop?", images=[shot()])
    archive(api, "why is the build red?", images=[shot()])
    archive(api, "what changed in this pull request?", "7", images=[shot()])
    say(api, "is it merged?", "7", images=[shot()])
    chat = api._assistant_chat("demo")
    chat.allow_all = True
    say(api, "start it", images=[shot()])
    proc = chat.procs["p1"]["proc"]
    assert proc.poll() is None
    # demo-2, whose id starts with demo's: the same, without the command.
    archive(api, "how does a piece drop?", images=[shot()], project="demo-2")
    archive(api, "what changed in this pull request?", "7", images=[shot()], project="demo-2")
    say(api, "is it merged?", "7", images=[shot()], project="demo-2")
    say(api, "what is on the board?", images=[shot()], project="demo-2")

    before = on_disk(tmp_path)
    mine, others = of_project(before, "demo"), of_project(before, "demo-2")
    assert {**mine, **others} == before
    for files in (mine, others):
        project = "demo" if files is mine else "demo-2"
        archived = 2 if files is mine else 1
        assert sum(name.endswith(".json") for name in files) == archived + 3            # with the item's archived one, and the two current
        assert sum(name.endswith(".png") for name in files) == archived + 3             # each with its screenshot
        assert f"{project}.json" in files and f"{project}/items/7.json" in files
    assert "demo/project-p1.log" in mine and "serving" in mine["demo/project-p1.log"].decode()
    assert history().scopes() == [("demo", ""), ("demo", "7"), ("demo-2", ""), ("demo-2", "7")]

    assert api.assistant_forget_project("demo") == {"deleted": 3}

    assert on_disk(tmp_path) == others                                  # every file of demo is gone, and no other
    assert history().scopes() == [("demo-2", ""), ("demo-2", "7")]
    proc.wait(timeout=5)
    assert proc.poll() is not None
    assert (tmp_path / "workspaces" / "demo" / ".git").is_dir()        # the checkout is not the chat's to delete
    # The chats that were open are dropped, and a save of one that outlived this writes nothing back.
    assert sorted(AssistantApi._assistant_chats) == ["demo-2", "demo-2#7"]
    chat.save()
    assert on_disk(tmp_path) == others
    assert api.assistant_history("demo") == {"conversations": []} and len(ids(api.assistant_history("demo-2"))) == 1
    assert api.assistant_open("demo")["events"] == [] and api.assistant_open("demo", "7")["events"] == []
    assert [e["type"] for e in api.assistant_open("demo-2")["events"]] == ["user", "text"]

    # Nothing is left to delete the second time, and a project that never had a chat is not an error.
    assert api.assistant_forget_project("demo") == {"deleted": 0} and api.assistant_forget_project("never") == {"deleted": 0}
    assert on_disk(tmp_path) == others


def test_forgetting_a_project_works_from_the_files_alone_and_refuses_an_id_that_is_not_one(tmp_path):
    api = Api()
    archive(api, "how does a piece drop?", images=[shot()])
    archive(api, "what changed in this pull request?", "7", images=[shot()])
    say(api, "what is on the board?", images=[shot()])
    (folder(tmp_path) / "notes.txt").write_text("not a conversation")       # the history does not list it; it goes with the folder
    AssistantApi._assistant_chats.clear()           # as after a restart: no chat of the project is open
    unchanged = on_disk(tmp_path)

    for project_id in BAD_PROJECTS:
        with pytest.raises(ValueError, match="Unknown project."):
            api.assistant_forget_project(project_id)
    assert on_disk(tmp_path) == unchanged and AssistantApi._assistant_chats == {}

    # The project is not looked up: it has just been removed from the factory.
    api._assistant_project = lambda project_id: (_ for _ in ()).throw(KeyError(project_id))
    assert api.assistant_forget_project("demo") == {"deleted": 2}
    assert on_disk(tmp_path) == {} and AssistantApi._assistant_chats == {}


def test_forgetting_a_project_stops_an_answer_that_waits_for_an_approval_and_it_writes_nothing_back(tmp_path):
    (tmp_path / "workspaces" / "demo" / ".git").mkdir(parents=True)        # run_command only asks that something is checked out
    command = {"toolUse": {"toolUseId": "t-1", "name": "run_command", "input": {"command": "echo hello > said.txt"}}}
    api = Api([[{"text": "One row each tick."}], [command], [{"text": "Not run."}]])
    archive(api, "how does a piece drop?", images=[shot()])
    api.assistant_send("demo", "say hello", images=[shot()])
    chat = api._assistant_chat("demo")
    deadline = time.time() + 20
    while not chat.waiting:
        assert time.time() < deadline, "the command never asked for approval"
        time.sleep(0.02)
    assert chat.running and len(list(chat.images.iterdir())) == 1

    assert api.assistant_forget_project("demo") == {"deleted": 1}

    # The answer is over, the command was not run, and the end of the run saved nothing.
    assert not chat.running and chat.stop and chat.archived and not chat.waiting
    assert not (tmp_path / "workspaces" / "demo" / "said.txt").exists()
    assert on_disk(tmp_path) == {} and AssistantApi._assistant_chats == {}
