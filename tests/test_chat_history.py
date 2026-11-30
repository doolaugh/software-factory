"""The store of the assistant's past conversations: local files, one conversation each."""

import ast
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

from desktop import chat_history
from desktop.chat_history import History, LocalHistory


@pytest.fixture
def history(tmp_path):
    return LocalHistory(tmp_path / "chats")


def record(title="How does drop() work?", active_at=2000.0, said=2, **fields):
    """A conversation as the chat saves it, plus the metadata: `said` messages, and events that are none."""
    events = [{"id": f"e{n}", "type": "text" if n % 2 else "user", "text": f"line {n}", "v": n + 1} for n in range(said)]
    events += [{"id": "t1", "type": "tool", "name": "read_file", "state": "done"}, {"id": "n1", "type": "note", "text": "Stopped."}]
    return {"id": uuid.uuid4().hex, "title": title, "created_at": 1000.0, "active_at": active_at,
            "messages": [{"role": "user", "content": [{"text": "line 0"}]}], "events": events,
            "usage": {"input_tokens": 240, "output_tokens": 74, "cache_read_tokens": 0, "cache_write_tokens": 0}, **fields}


def shots(folder, **files):
    folder.mkdir(parents=True)
    for name, data in files.items():
        (folder / name).write_bytes(data)
    return folder


def files_under(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()) if root.exists() else []


def test_a_conversation_is_one_file_in_its_chats_folder_with_its_screenshots_beside_it(history, tmp_path):
    root = tmp_path / "chats"
    of_project, of_item = record(), record("Why did item 7 fail?")
    images = shots(tmp_path / "live.images", **{"0123456789ab.png": b"\x89PNG one", "ba9876543210.jpeg": b"two"})

    assert history.save("demo", "", of_project, images=images) is None
    history.save("demo", "7", of_item)

    saved = root / "demo" / "history" / "project" / f"{of_project['id']}.json"
    assert json.loads(saved.read_text()) == of_project
    assert json.loads((root / "demo" / "history" / "items" / "7" / f"{of_item['id']}.json").read_text()) == of_item
    kept = saved.with_name(f"{of_project['id']}.images")
    assert {p.name: p.read_bytes() for p in kept.iterdir()} == {"0123456789ab.png": b"\x89PNG one", "ba9876543210.jpeg": b"two"}
    assert not images.exists()                                          # moved, not copied
    assert files_under(root) == sorted([
        f"demo/history/project/{of_project['id']}.json", f"demo/history/project/{of_project['id']}.images/0123456789ab.png",
        f"demo/history/project/{of_project['id']}.images/ba9876543210.jpeg", f"demo/history/items/7/{of_item['id']}.json"])
    # An item id is taken as the chat takes it: a number is the same item.
    assert [s["id"] for s in history.list("demo", 7)] == [of_item["id"]]


def test_saving_again_replaces_the_record_and_keeps_or_replaces_the_screenshots(history, tmp_path):
    first = record(active_at=2000.0)
    history.save("demo", "", first, images=shots(tmp_path / "a.images", **{"0123456789ab.png": b"old"}))
    kept = tmp_path / "chats" / "demo" / "history" / "project" / f"{first['id']}.images"

    longer = {**first, "title": "Renamed", "active_at": 3000.0}
    history.save("demo", "", longer)                                     # no folder given: the screenshots stay
    assert history.load("demo", "", first["id"]) == longer
    assert [p.name for p in kept.iterdir()] == ["0123456789ab.png"]

    history.save("demo", "", longer, images=tmp_path / "never-made.images")     # nor does a folder that isn't there
    assert [p.name for p in kept.iterdir()] == ["0123456789ab.png"]

    history.save("demo", "", longer, images=shots(tmp_path / "b.images", **{"ba9876543210.gif": b"new"}))
    assert {p.name: p.read_bytes() for p in kept.iterdir()} == {"ba9876543210.gif": b"new"}      # replaced, not merged
    assert [s["title"] for s in history.list("demo")] == ["Renamed"]


def test_list_is_newest_first_and_holds_only_that_chats_conversations(history):
    old, new, middle = record("Old", 1000.0, said=1), record("New", 3000.0, said=4), record("Middle", 2000.0, said=0)
    for r in (old, new, middle):
        history.save("demo", "", r)
    seven, eight, elsewhere = record("About 7", 5000.0), record("About 8", 6000.0), record("Other project", 7000.0)
    history.save("demo", "7", seven)
    history.save("demo", "8", eight)
    history.save("other", "", elsewhere)

    assert history.list("demo") == [
        {"id": new["id"], "title": "New", "created_at": 1000.0, "active_at": 3000.0, "messages": 4, "item_id": ""},
        {"id": middle["id"], "title": "Middle", "created_at": 1000.0, "active_at": 2000.0, "messages": 0, "item_id": ""},
        {"id": old["id"], "title": "Old", "created_at": 1000.0, "active_at": 1000.0, "messages": 1, "item_id": ""}]
    assert history.list("demo", "7") == [
        {"id": seven["id"], "title": "About 7", "created_at": 1000.0, "active_at": 5000.0, "messages": 2, "item_id": "7"}]
    assert [s["id"] for s in history.list("demo", "8")] == [eight["id"]]
    assert [s["id"] for s in history.list("other")] == [elsewhere["id"]]
    assert history.list("demo", "9") == [] and history.list("empty") == []
    assert files_under(history.root / "empty") == []                    # looking creates nothing


def test_load_returns_the_record_and_hands_its_screenshots_over(history, tmp_path):
    saved = record()
    history.save("demo", "7", saved, images=shots(tmp_path / "a.images", **{"0123456789ab.png": b"shot"}))
    folder = tmp_path / "chats" / "demo" / "history" / "items" / "7"

    assert history.load("demo", "7", saved["id"]) == saved              # reading alone moves nothing
    assert (folder / f"{saved['id']}.images" / "0123456789ab.png").read_bytes() == b"shot"

    # Reopened: the screenshots go where the live chat keeps its own, in place of what was left there.
    live = shots(tmp_path / "chats" / "demo" / "items" / "7.images", **{"ffffffffffff.png": b"of the chat before"})
    assert history.load("demo", "7", saved["id"], images_to=live) == saved
    assert {p.name: p.read_bytes() for p in live.iterdir()} == {"0123456789ab.png": b"shot"}
    assert not (folder / f"{saved['id']}.images").exists() and (folder / f"{saved['id']}.json").exists()

    # A conversation without screenshots moves nothing, to a folder that need not exist yet.
    plain = record()
    history.save("demo", "", plain)
    assert history.load("demo", "", plain["id"], images_to=tmp_path / "chats" / "demo.images") == plain
    assert not (tmp_path / "chats" / "demo.images").exists()
    assert [p.name for p in live.iterdir()] == ["0123456789ab.png"]

    with pytest.raises(KeyError):
        history.load("demo", "7", uuid.uuid4().hex)
    with pytest.raises(KeyError):                                       # it is the item's, not the project's
        history.load("demo", "", saved["id"])
    with pytest.raises(KeyError):
        history.load("nothing-here", "", saved["id"], images_to=tmp_path / "x.images")
    assert not (tmp_path / "x.images").exists()


def test_delete_removes_the_file_and_its_screenshots(history, tmp_path):
    gone, stays = record("Gone"), record("Stays")
    history.save("demo", "", gone, images=shots(tmp_path / "a.images", **{"0123456789ab.png": b"shot"}))
    history.save("demo", "", stays, images=shots(tmp_path / "b.images", **{"ba9876543210.png": b"kept"}))
    assert len(history.list("demo")) == 2

    assert history.delete("demo", "", gone["id"]) is True
    assert files_under(tmp_path / "chats") == sorted([
        f"demo/history/project/{stays['id']}.json", f"demo/history/project/{stays['id']}.images/ba9876543210.png"])
    assert not (tmp_path / "chats" / "demo" / "history" / "project" / f"{gone['id']}.images").exists()
    assert [s["title"] for s in history.list("demo")] == ["Stays"]
    with pytest.raises(KeyError):
        history.load("demo", "", gone["id"])

    assert history.delete("demo", "", gone["id"]) is False              # already gone
    assert history.delete("demo", "7", stays["id"]) is False            # another chat's
    assert history.delete("never-seen", "", stays["id"]) is False
    assert [s["title"] for s in history.list("demo")] == ["Stays"]


def test_save_is_atomic_and_leaves_no_temporary_file(history, tmp_path, monkeypatch):
    saved = record("First")
    history.save("demo", "", saved, images=shots(tmp_path / "a.images", **{"0123456789ab.png": b"shot"}))
    history.save("demo", "7", record())
    assert [f for f in files_under(tmp_path / "chats") if not f.endswith((".json", ".png"))] == []
    assert not list((tmp_path / "chats").rglob("*.tmp"))

    # The disk fills up halfway through writing the longer record: the one saved before is still whole.
    whole = Path.write_text

    def half(self, data, *args, **kwargs):
        whole(self, data[: len(data) // 2], *args, **kwargs)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_text", half)
    with pytest.raises(OSError):
        history.save("demo", "", {**saved, "title": "Second", "events": saved["events"] * 50},
                     images=shots(tmp_path / "b.images", **{"ba9876543210.png": b"newer"}))
    monkeypatch.undo()
    assert history.load("demo", "", saved["id"]) == saved and [s["title"] for s in history.list("demo")] == ["First"]
    assert not list((tmp_path / "chats").rglob("*.tmp"))
    # ... and the screenshots were not taken from the chat for a record that was not written.
    assert (tmp_path / "b.images" / "ba9876543210.png").read_bytes() == b"newer"
    assert [p.name for p in (tmp_path / "chats" / "demo" / "history" / "project" / f"{saved['id']}.images").iterdir()] == ["0123456789ab.png"]

    # A record that can't be written as JSON is refused before anything is touched.
    with pytest.raises(TypeError):
        history.save("demo", "", {**saved, "events": [object()]})
    assert history.load("demo", "", saved["id"]) == saved and not list((tmp_path / "chats").rglob("*.tmp"))


def test_list_skips_what_is_not_a_conversation_and_fills_in_missing_metadata(history, tmp_path):
    good = record("Good", 5000.0)
    history.save("demo", "", good)
    folder = tmp_path / "chats" / "demo" / "history" / "project"
    half_written, corrupt, not_a_record, bare, odd = (uuid.uuid4().hex for _ in range(5))
    (folder / f"{half_written}.json").write_text(json.dumps(record())[:150])       # cut off mid-write
    (folder / f"{corrupt}.json").write_bytes(b"\xff\xfe not json at all")
    (folder / f"{not_a_record}.json").write_text("[1, 2, 3]")
    (folder / f"{uuid.uuid4().hex}.tmp").write_text(json.dumps(record("Never finished")))     # a save that was interrupted
    (folder / "notes.json").write_text(json.dumps(record("Not named by an id")))
    (folder / f"{uuid.uuid4().hex}.images").mkdir()
    # Records from before the metadata existed, or with values that are no title and no time.
    (folder / f"{bare}.json").write_text(json.dumps({"messages": [], "events": [{"type": "user", "text": "hi"}], "usage": {}}))
    os.utime(folder / f"{bare}.json", (1234.5, 1234.5))
    (folder / f"{odd}.json").write_text(json.dumps({"id": "something else", "title": "  ", "created_at": "yesterday",
                                                    "active_at": None, "events": "none", "messages": []}))
    os.utime(folder / f"{odd}.json", (99.0, 99.0))

    assert history.list("demo") == [
        {"id": good["id"], "title": "Good", "created_at": 1000.0, "active_at": 5000.0, "messages": 2, "item_id": ""},
        {"id": bare, "title": "Untitled conversation", "created_at": 1234.5, "active_at": 1234.5, "messages": 1, "item_id": ""},
        {"id": odd, "title": "Untitled conversation", "created_at": 99.0, "active_at": 99.0, "messages": 0, "item_id": ""}]
    # What list() doesn't show can't be opened, and can still be cleared away.
    with pytest.raises(KeyError):
        history.load("demo", "", corrupt)
    assert history.delete("demo", "", corrupt) is True and not (folder / f"{corrupt}.json").exists()
    assert history.load("demo", "", bare) == {"messages": [], "events": [{"type": "user", "text": "hi"}], "usage": {}}


def test_a_second_listing_reads_only_the_files_that_changed(history, tmp_path, monkeypatch):
    records = [record(f"Chat {n}", 1000.0 + n) for n in range(3)]
    for r in records:
        history.save("demo", "", r)
    folder = tmp_path / "chats" / "demo" / "history" / "project"
    (folder / f"{uuid.uuid4().hex}.json").write_text("{ not json")
    parsed, held = [], []
    loads = json.loads

    def counting(text, *args, **kwargs):
        parsed.append(text)
        return loads(text, *args, **kwargs)

    monkeypatch.setattr(chat_history.json, "loads", counting)
    first = history.list("demo")
    assert [s["title"] for s in first] == ["Chat 2", "Chat 1", "Chat 0"] and len(parsed) == 4
    del parsed[:]
    first[0]["title"] = "changed by the caller"                         # the caller's copy, not the store's
    assert [s["title"] for s in history.list("demo")] == ["Chat 2", "Chat 1", "Chat 0"]
    assert parsed == []                                                 # nothing was read again, the corrupt file neither

    history.save("demo", "", {**records[0], "title": "Chat 0, continued", "active_at": 9000.0})
    added = record("Written by another process", 500.0)
    (folder / f"{added['id']}.json").write_text(json.dumps(added))
    history.delete("demo", "", records[1]["id"])
    assert [s["title"] for s in history.list("demo")] == ["Chat 0, continued", "Chat 2", "Written by another process"]
    assert len(parsed) == 2
    # Another chat's listing is its own.
    assert history.list("demo", "7") == [] and [s["title"] for s in history.list("demo")][0] == "Chat 0, continued"


@pytest.mark.parametrize("project_id, item_id, conversation_id", [
    ("../x", "", "0" * 32),
    ("Demo", "", "0" * 32),                     # upper case
    ("", "", "0" * 32),
    (None, "", "0" * 32),
    ("demo/history", "", "0" * 32),
    ("-demo", "", "0" * 32),
    ("d" * 41, "", "0" * 32),
    ("demo", "../x", "0" * 32),
    ("demo", "..", "0" * 32),
    ("demo", "7/8", "0" * 32),
    ("demo", ".hidden", "0" * 32),
    ("demo", "i" * 61, "0" * 32),
    ("demo", "", "0" * 31),                     # one short
    ("demo", "", "0" * 33),
    ("demo", "", "A" * 32),
    ("demo", "", "../" + "0" * 29),
    ("demo", "", "0" * 32 + "\n"),
    ("demo", "", ""),
    ("demo", "", None),
    ("demo", "7", "../../project/" + "0" * 18),
])
def test_an_id_that_is_not_one_is_refused_before_anything_is_touched(history, tmp_path, project_id, item_id, conversation_id):
    kept = record()
    history.save("demo", "", kept)
    images = shots(tmp_path / "live.images", **{"0123456789ab.png": b"shot"})
    before = files_under(tmp_path)

    with pytest.raises(ValueError):
        history.save(project_id, item_id, {**record(), "id": conversation_id}, images=images)
    with pytest.raises(ValueError):
        history.load(project_id, item_id, conversation_id, images_to=tmp_path / "to.images")
    with pytest.raises(ValueError):
        history.delete(project_id, item_id, conversation_id)
    if (project_id, item_id) not in (("demo", ""), ("demo", "7")):      # the chat itself is named wrongly
        with pytest.raises(ValueError):
            history.list(project_id, item_id)
    if project_id not in ("demo", None):                                # None asks for every project
        with pytest.raises(ValueError):
            history.scopes(project_id)
    assert files_under(tmp_path) == before and history.load("demo", "", kept["id"]) == kept
    assert sorted(p.name for p in tmp_path.iterdir()) == ["chats", "live.images"]


def test_a_record_without_an_id_is_not_saved(history, tmp_path):
    for bad in ({}, {"title": "No id"}, {"id": 7}, None, [record()]):
        with pytest.raises(ValueError):
            history.save("demo", "", bad)
    assert not (tmp_path / "chats").exists()


def test_scopes_are_the_chats_that_have_a_conversation(history, tmp_path):
    assert history.scopes() == [] and history.scopes("demo") == []      # no folder yet
    root = tmp_path / "chats"
    emptied = record()
    history.save("demo", "", record())
    history.save("demo", "7", record())
    history.save("demo", "7", record())
    history.save("demo", "PROJ-12", record())
    history.save("demo", "8", emptied)
    history.save("other", "3", record())
    history.delete("demo", "8", emptied["id"])                          # its folder stays, with nothing in it
    # What the chat itself keeps beside the history is no archived conversation.
    (root / "live-only" / "items").mkdir(parents=True)
    (root / "live-only.json").write_text("{}")
    (root / "live-only" / "items" / "4.json").write_text("{}")
    (root / "live-only" / "server.log").write_text("listening")
    (root / "demo" / "history" / "items" / "9").mkdir()
    (root / "demo" / "history" / "items" / "9" / f"{uuid.uuid4().hex}.tmp").write_text("{")

    assert history.scopes() == [("demo", ""), ("demo", "7"), ("demo", "PROJ-12"), ("other", "3")]
    assert history.scopes("demo") == [("demo", ""), ("demo", "7"), ("demo", "PROJ-12")]
    assert history.scopes("other") == [("other", "3")]
    assert history.scopes("live-only") == [] and history.scopes("unknown") == []
    # Every scope can be listed, which is what expiry will do.
    assert [len(history.list(*scope)) for scope in history.scopes()] == [1, 2, 1, 1]


def test_the_store_is_the_interface_and_needs_only_the_standard_library(history):
    methods = {name for name, value in vars(History).items() if callable(value) and not name.startswith("_")}
    assert methods == {"list", "search", "load", "save", "delete", "scopes"}
    assert all(callable(getattr(LocalHistory, name)) for name in methods)
    store: History = history                                            # what the chat will hold
    assert store.list("demo") == []

    tree = ast.parse(Path(chat_history.__file__).read_text())
    imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imported |= {(node.module or "").split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert imported <= set(sys.stdlib_module_names), imported - set(sys.stdlib_module_names)
    assert "desktop" not in imported and "boto3" not in imported
