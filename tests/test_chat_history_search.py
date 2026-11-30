"""Searching the store of the assistant's past conversations: words in titles and in what was said."""

import json
import os
import time
import uuid

import pytest

from desktop import chat_history
from desktop.chat_history import LocalHistory


@pytest.fixture
def history(tmp_path):
    return LocalHistory(tmp_path / "chats")


def said(*texts):
    """Messages in turn, the person first: the events the chat keeps for them."""
    return [{"id": f"e{n}", "type": "text" if n % 2 else "user", "text": text, "v": n + 1} for n, text in enumerate(texts)]


def record(title, *texts, active_at=2000.0, events=None):
    return {"id": uuid.uuid4().hex, "title": title, "created_at": 1000.0, "active_at": active_at,
            "messages": [{"role": "user", "content": [{"text": "what the model was sent is not searched: zebra"}]}],
            "events": said(*texts) if events is None else events, "usage": {}}


def keep(history, *records, project="demo", item=""):
    for r in records:
        history.save(project, item, r)
    return records


def titles(found):
    return [s["title"] for s in found]


def test_a_conversation_is_found_by_its_title_and_by_what_either_side_said(history):
    by_title, by_person, by_assistant, neither = keep(
        history,
        record("Why is the deploy slow?", "It takes ten minutes.", "The image is rebuilt every time.", active_at=4000.0),
        record("Monday", "Can the sandbox reach the registry?", "Yes, through the proxy.", active_at=3000.0),
        record("Tuesday", "What does the gate run?", "The compiler, then pytest with coverage.", active_at=2000.0),
        record("Wednesday", "Nothing of interest.", "Indeed.", active_at=1000.0))

    assert history.search("demo", "deploy") == [
        {"id": by_title["id"], "title": "Why is the deploy slow?", "created_at": 1000.0, "active_at": 4000.0,
         "messages": 2, "item_id": "", "excerpt": "It takes ten minutes."}]       # in the title only: how it starts
    assert history.search("demo", "registry") == [
        {"id": by_person["id"], "title": "Monday", "created_at": 1000.0, "active_at": 3000.0,
         "messages": 2, "item_id": "", "excerpt": "Can the sandbox reach the registry?"}]
    assert history.search("demo", "coverage") == [
        {"id": by_assistant["id"], "title": "Tuesday", "created_at": 1000.0, "active_at": 2000.0,
         "messages": 2, "item_id": "", "excerpt": "The compiler, then pytest with coverage."}]
    assert history.search("demo", "the") == [{**s, "excerpt": e} for s, e in zip(history.list("demo")[:3], [
        "The image is rebuilt every time.", "Can the sandbox reach the registry?", "What does the gate run?"])]  # newest first
    assert titles(history.search("demo", "day")) == ["Monday", "Tuesday", "Wednesday"]      # part of a word is enough
    assert history.search("demo", "zebra") == [] and history.search("demo", "kangaroo") == []
    assert history.search("other", "deploy") == [] and not (history.root / "other").exists()


def test_case_does_not_matter_in_the_query_or_in_the_conversation(history):
    keep(history, record("DEPLOY notes", "The Straße was CLOSED.", "ok"), record("Other", "nothing", "here"))

    for query in ("deploy", "Deploy", "DEPLOY", "closed", "Closed", "STRASSE", "straße", "  dePLoy \n CLOSED "):
        assert titles(history.search("demo", query)) == ["DEPLOY notes"], query
    # Folding made the text longer than it is ("ß" is "ss"): the excerpt is still cut from what was written.
    long = record("Long", "x " * 200 + "the Straße was CLOSED " + "y " * 200, active_at=3000.0)
    keep(history, long)
    excerpt = history.search("demo", "closed")[0]["excerpt"]
    assert "Straße was CLOSED" in excerpt and excerpt.startswith("…x ") and excerpt.endswith(" y…")


def test_every_word_of_the_query_must_occur_in_the_title_or_the_text(history):
    keep(history,
         record("Flaky test", "It fails on the retry.", "The timeout is too short.", active_at=3000.0),
         record("Retry budget", "How many are there?", "Three, then the item fails.", active_at=2000.0),
         record("Unrelated", "The timeout of the proxy", "is a minute.", active_at=1000.0))

    assert titles(history.search("demo", "retry timeout")) == ["Flaky test"]                # in two different messages
    assert titles(history.search("demo", "timeout retry")) == ["Flaky test"]
    assert titles(history.search("demo", "retry fails")) == ["Flaky test", "Retry budget"]  # one in the title, one said
    assert titles(history.search("demo", "flaky short")) == ["Flaky test"]
    assert titles(history.search("demo", "retry retry")) == ["Flaky test", "Retry budget"]
    assert history.search("demo", "retry timeout minute") == []
    assert history.search("demo", "retry proxy") == []                                      # each is somewhere, never together


def test_only_the_title_and_what_was_said_are_searched(history):
    events = [
        {"id": "e0", "type": "user", "text": "Look at this.", "images": [{"id": "0123456789ab.png", "name": "walrus-dashboard.png"}]},
        {"id": "t1", "type": "tool", "name": "run_command", "state": "done", "summary": "grep ocelot", "output": "found a narwhal",
         "ask": "Run grep pangolin?"},
        {"id": "n1", "type": "note", "text": "Stopped by the heron."},
        {"id": "x1", "type": "error", "text": "The ibis is unavailable."},
        {"id": "e1", "type": "text", "text": "It shows the queue."},
        {"id": "e2", "type": "text", "text": ["not", "text"]}, "not an event", None]
    kept, = keep(history, record("A screenshot", events=events))

    for word in ("walrus", "dashboard", "png", "0123456789ab", "ocelot", "narwhal", "pangolin", "run_command", "heron",
                 "stopped", "ibis", "unavailable", "done", "zebra", "user", kept["id"][:8]):
        assert history.search("demo", word) == [], word
    assert history.search("demo", "queue narwhal") == []
    assert titles(history.search("demo", "queue screenshot look")) == ["A screenshot"]


def test_the_excerpt_is_a_short_line_around_the_first_word_found(history):
    start = "We looked at the logs of the sandbox for a while and found nothing at all in them. "
    long = start + "filler " * 60 + "Then the\n\n   capybara\tappeared in the   trace, twice. " + "padding " * 60 + "capybara again."
    keep(history,
         record("Long", "Short question?", long, active_at=3000.0),
         record("Capybara care", long.replace("capybara", "animal"), "Second message.", active_at=2000.0),
         record("No messages capybara", events=[{"id": "n1", "type": "note", "text": "Stopped."}], active_at=1000.0))

    in_text, in_title, nothing_said = (s["excerpt"] for s in history.search("demo", "CAPYBARA"))
    assert "Then the capybara appeared in the trace, twice." in in_text             # whitespace collapsed, case kept
    assert in_text.startswith("…filler ") and in_text.endswith(" padding…")         # cut between words, at both ends
    assert 100 < len(in_text) <= chat_history.EXCERPT + 2 and "\n" not in in_text
    assert in_title.startswith("We looked at the logs of the sandbox") and in_title.endswith(" filler…")
    assert 100 < len(in_title) <= chat_history.EXCERPT + 1 and "capybara" not in in_title.casefold()
    assert nothing_said == ""

    # The first place any of the words is, in the first message that has one; a word at an end is not cut off.
    assert history.search("demo", "trace question")[0]["excerpt"] == "Short question?"
    at_start, at_end = history.search("demo", "looked")[0]["excerpt"], history.search("demo", "again")[0]["excerpt"]
    assert at_start.startswith("We looked at the logs") and at_start.endswith("…") and len(at_start) <= chat_history.EXCERPT + 1
    assert at_end.startswith("…") and at_end.endswith("padding capybara again.") and len(at_end) <= chat_history.EXCERPT + 1
    # Text with nowhere to cut between words is cut where the length says.
    keep(history, record("Unbroken", "a" * 300 + "needle" + "b" * 300))
    assert history.search("demo", "needle")[0]["excerpt"] == "…" + "a" * 67 + "needle" + "b" * 67 + "…"


def test_an_empty_query_is_the_list_with_no_excerpts(history):
    keep(history, record("Old", "one", active_at=1000.0), record("New", "two", active_at=3000.0), record("Middle", active_at=2000.0))
    keep(history, record("Of item 7", "three", active_at=2500.0), item="7")

    listed = history.list("demo")
    assert titles(listed) == ["New", "Middle", "Old"]
    for query in ("", "   ", "\n\t "):
        assert history.search("demo", query) == [{**s, "excerpt": ""} for s in listed]
    assert history.search("demo", "", "7") == [{**s, "excerpt": ""} for s in history.list("demo", "7")]
    assert titles(history.search("demo", " ", items=True)) == ["New", "Of item 7", "Middle", "Old"]
    assert history.search("demo", "", "9") == [] and history.search("empty", "") == []


def test_the_items_of_a_project_are_searched_only_when_asked_for(history):
    of_project, = keep(history, record("Project chat", "The otter is in the pipeline.", active_at=2000.0))
    of_seven, = keep(history, record("Why did 7 fail?", "An otter broke it.", active_at=3000.0), item="7")
    of_eight, = keep(history, record("About 8", "No otter here. Or is there?", active_at=1000.0), item="8")
    keep(history, record("About 8, again", "Nothing.", active_at=5000.0), item="8")
    keep(history, record("Elsewhere", "Another project's otter.", active_at=9000.0), project="other")
    keep(history, record("Elsewhere, item 7", "Another project's otter.", active_at=9000.0), project="other", item="7")

    assert [(s["id"], s["item_id"]) for s in history.search("demo", "otter")] == [(of_project["id"], "")]
    assert [(s["id"], s["item_id"]) for s in history.search("demo", "otter", items=True)] == [
        (of_seven["id"], "7"), (of_project["id"], ""), (of_eight["id"], "8")]                # newest first across them
    assert history.search("demo", "otter", items=True)[0] == {
        "id": of_seven["id"], "title": "Why did 7 fail?", "created_at": 1000.0, "active_at": 3000.0, "messages": 1,
        "item_id": "7", "excerpt": "An otter broke it."}
    # One item's chat is that item alone, whatever `items` says, and a number names it as text does.
    for found in (history.search("demo", "otter", "7"), history.search("demo", "otter", "7", items=True),
                  history.search("demo", "otter", 7), history.search("demo", "otter", item_id="7", items=True)):
        assert [(s["id"], s["item_id"]) for s in found] == [(of_seven["id"], "7")]
    assert [s["item_id"] for s in history.search("demo", "otter", "8")] == ["8"]
    assert history.search("demo", "otter", "9") == [] and history.search("demo", "pipeline", "7") == []
    assert titles(history.search("demo", "8", items=True)) == ["About 8, again", "About 8"]  # none of the project's own

    for project_id, item_id in (("../x", ""), ("Demo", ""), ("demo", "../x"), ("demo", "7/8")):
        with pytest.raises(ValueError):
            history.search(project_id, "otter", item_id)


def test_files_that_are_no_conversation_are_passed_over_and_nothing_is_written(history, tmp_path):
    good, = keep(history, record("Good", "A heron.", active_at=5000.0))
    folder = tmp_path / "chats" / "demo" / "history" / "project"
    bare = uuid.uuid4().hex
    (folder / f"{uuid.uuid4().hex}.json").write_text(json.dumps(record("heron", "heron"))[:150])    # cut off mid-write
    (folder / f"{uuid.uuid4().hex}.json").write_bytes(b"\xff\xfe heron")
    (folder / f"{uuid.uuid4().hex}.json").write_text('["heron"]')
    (folder / f"{uuid.uuid4().hex}.tmp").write_text(json.dumps(record("heron", "heron")))
    (folder / "notes.json").write_text(json.dumps(record("heron", "heron")))
    (folder / f"{bare}.json").write_text(json.dumps({"title": 7, "events": [{"type": "user", "text": "An untitled heron."}]}))
    os.utime(folder / f"{bare}.json", (1234.5, 1234.5))
    before = sorted(str(p) for p in tmp_path.rglob("*"))

    found = history.search("demo", "heron")
    assert [(s["id"], s["title"], s["excerpt"]) for s in found] == [
        (good["id"], "Good", "A heron."), (bare, "Untitled conversation", "An untitled heron.")]
    assert history.search("demo", "untitled conversation") == []        # a title nobody gave is not searched
    assert [s["id"] for s in history.search("demo", "")] == [good["id"], bare]
    assert sorted(str(p) for p in tmp_path.rglob("*")) == before


def test_one_conversation_is_read_at_a_time_and_only_summaries_are_kept(history, monkeypatch):
    for n in range(6):
        keep(history, record(f"Chat {n}", "the ferret " + "word " * 2000, active_at=1000.0 + n))
    alive, most = set(), []
    loads = json.loads

    class Record(dict):
        def __del__(self):
            alive.discard(id(self))

    def counting(text, *args, **kwargs):
        record = Record(loads(text, *args, **kwargs))
        alive.add(id(record))
        most.append(len(alive))
        return record

    monkeypatch.setattr(chat_history.json, "loads", counting)
    found = history.search("demo", "ferret")
    assert len(found) == 6 and len(most) == 6 and max(most) == 1 and not alive
    assert all(set(s) == {"id", "title", "created_at", "active_at", "messages", "item_id", "excerpt"} for s in found)
    assert len(json.dumps(found)) < 6 * 400


def test_three_hundred_conversations_are_searched_in_seconds(history):
    texts = [f"Message {n} of the conversation, about the gate, the sandbox and the pull request it opened. " * 4 for n in range(20)]
    for n in range(300):
        own = texts[:10] + [f"Number {n} is where the wombat{n} was mentioned."] + texts[11:]
        keep(history, record(f"Conversation {n}", *own, active_at=1000.0 + n), item="7" if n % 3 == 0 else "")

    started = time.monotonic()
    one = history.search("demo", "wombat123", items=True)
    all_of_them = history.search("demo", "WOMBAT pull request", items=True)
    none = history.search("demo", "gate wallaby", items=True)
    took = time.monotonic() - started

    assert [(s["title"], s["item_id"], s["messages"]) for s in one] == [("Conversation 123", "7", 20)]
    assert "wombat123" in one[0]["excerpt"] and len(one[0]["excerpt"]) <= 160
    assert [s["title"] for s in all_of_them] == [f"Conversation {n}" for n in reversed(range(300))]
    assert all("the gate, the sandbox and the pull request" in s["excerpt"] for s in all_of_them)
    assert len(history.search("demo", "wombat")) == 200 and none == []
    assert took < 5, f"three searches of 300 conversations took {took:.1f}s"
