"""Archived Assistant conversations expire after N days without a message, when the person turns that on."""

import importlib
import json
import sys
import threading
import types
import uuid

import pytest

from desktop import assistant_api, chat_history
from desktop.assistant_api import AssistantApi
from desktop.chat_history import LocalHistory

DAY = 86400
NOW = 1_800_000_000.0


class Api(AssistantApi):
    def __init__(self, **settings):
        self.settings = {"region": "us-west-2", **settings}

    def _config(self):
        return self.settings

    def _save_config(self, **fields):
        self.settings.update(fields)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(assistant_api, "CHATS", tmp_path / "chats")
    return tmp_path / "chats"


@pytest.fixture
def history(root):
    return LocalHistory(root)


@pytest.fixture
def clock(monkeypatch):
    """The time the check reads when it is not given one."""
    monkeypatch.setattr(chat_history.time, "time", lambda: NOW)
    return NOW


def archive(history, days_ago, project_id="demo", item_id="", shot=True, now=NOW):
    """An archived conversation last active `days_ago` days before `now`, with a screenshot. Returns its file."""
    record = {"id": uuid.uuid4().hex, "title": "How does drop() work?", "created_at": now - 400 * DAY,
              "active_at": now - days_ago * DAY, "messages": [{"role": "user", "content": [{"text": "hello"}]}],
              "events": [{"id": "e0", "type": "user", "text": "hello", "v": 1}], "usage": {}}
    images = None
    if shot:
        images = history.root.parent / f"{record['id']}.live.images"
        images.mkdir(parents=True)
        (images / "0123456789ab.png").write_bytes(b"\x89PNG")
    history.save(project_id, item_id, record, images=images)
    return history._path(project_id, item_id, record["id"])


def current(root, days_ago, project_id="demo", item_id=""):
    """A chat's current conversation, as Chat keeps it: one file beside the history, and its screenshots."""
    path = root / project_id / "items" / f"{item_id}.json" if item_id else root / f"{project_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"id": uuid.uuid4().hex, "title": "Still open", "created_at": NOW - 400 * DAY,
                                "active_at": NOW - days_ago * DAY, "messages": [], "events": []}))
    path.with_suffix(".images").mkdir()
    (path.with_suffix(".images") / "ba9876543210.png").write_bytes(b"\x89PNG")
    return path


def files_under(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()) if root.exists() else []


# ---- chat_history.expire ---------------------------------------------------------------------------------------------

def test_older_than_the_days_is_removed_with_its_screenshots_and_newer_is_kept(history):
    old, recent = archive(history, 31), archive(history, 29)

    assert chat_history.expire(history, 30, now=NOW) == 1

    assert not old.exists() and not old.with_suffix(".images").exists()
    assert recent.exists() and [p.name for p in recent.with_suffix(".images").iterdir()] == ["0123456789ab.png"]
    assert [s["id"] for s in history.list("demo")] == [recent.stem]
    assert chat_history.expire(history, 30, now=NOW) == 0               # nothing left that is old enough


def test_item_conversations_and_other_projects_expire_by_the_same_rule(history):
    old = [archive(history, 31, item_id="7"), archive(history, 400, item_id="PROJ-12"), archive(history, 45, "other"),
           archive(history, 31, "other", "3", shot=False)]
    kept = [archive(history, 29, item_id="7"), archive(history, 0, item_id="PROJ-12"), archive(history, 29), archive(history, 1, "other", "3")]

    assert chat_history.expire(history, 30, now=NOW) == 4

    assert not any(p.exists() or p.with_suffix(".images").exists() for p in old)
    assert all(p.exists() and p.with_suffix(".images").is_dir() for p in kept)
    assert history.scopes() == [("demo", ""), ("demo", "7"), ("demo", "PROJ-12"), ("other", "3")]


@pytest.mark.parametrize("days", [0, -1, -30])
def test_no_days_removes_nothing_however_old(history, root, days):
    archive(history, 5000), archive(history, 5000, item_id="7")
    before = files_under(root)
    assert chat_history.expire(history, days, now=NOW) == 0
    assert files_under(root) == before


def test_the_limit_is_exact_and_the_time_is_now_unless_given(history, clock):
    at_the_limit = archive(history, 30)                                 # 30 days to the second: not older than 30 days
    just_past = archive(history, 30 + 1 / DAY)
    assert chat_history.expire(history, 30) == 1                        # `now` not given: the clock
    assert at_the_limit.exists() and not just_past.exists()
    assert chat_history.expire(history, 30, now=NOW + 1) == 1           # a second later it is
    assert not at_the_limit.exists()


def test_renaming_does_not_count_as_touching_it(history):
    path = archive(history, 31)
    record = json.loads(path.read_text())
    history.save("demo", "", {**record, "title": "Renamed today"})      # the file is new, its last message is not
    assert chat_history.expire(history, 30, now=NOW) == 1
    assert not path.exists()


def test_a_current_conversation_is_never_removed(history, root):
    of_project, of_item = current(root, 5000), current(root, 5000, item_id="7")
    other = current(root, 5000, "other")                                # a project with no archived conversation at all
    old = [archive(history, 31), archive(history, 31, item_id="7")]
    live = [p for path in (of_project, of_item, other) for p in (path, path.with_suffix(".images") / "ba9876543210.png")]

    assert chat_history.expire(history, 30, now=NOW) == 2
    assert chat_history.expire(history, 1, now=NOW + 5000 * DAY) == 0

    assert not any(p.exists() for p in old)
    assert files_under(root) == sorted(str(p.relative_to(root)) for p in live)


# ---- the setting ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("settings", [{}, {"assistant_history_days": 0}, {"assistant_history_days": None},
                                      {"assistant_history_days": "30"}, {"assistant_history_days": True},
                                      {"assistant_history_days": -5}, {"assistant_history_days": [30]}])
def test_without_the_setting_nothing_is_deleted_however_old(history, root, clock, settings):
    archive(history, 5000), archive(history, 5000, item_id="7"), current(root, 5000)
    before = files_under(root)
    assert Api(**settings)._assistant_expire_history() == 0
    assert files_under(root) == before


def test_the_check_honours_the_saved_days(history, root, clock):
    old, old_of_item = archive(history, 31), archive(history, 31, item_id="7")
    recent, recent_of_item = archive(history, 29), archive(history, 29, item_id="7")
    of_project, of_item = current(root, 5000), current(root, 5000, item_id="7")
    api = Api()
    assert api._assistant_expire_history() == 0                         # off until it is set

    assert api.assistant_set_history_days(30) == 30
    assert all(p.exists() for p in (old, old_of_item))                  # saving it removes nothing: the app's start does
    assert api._assistant_expire_history() == 2

    for gone in (old, old_of_item):
        assert not gone.exists() and not gone.with_suffix(".images").exists()
    for kept in (recent, recent_of_item, of_project, of_item):
        assert kept.exists() and kept.with_suffix(".images").is_dir()

    assert api.assistant_set_history_days(0) == 0                       # off again
    archive(history, 5000)
    assert api._assistant_expire_history() == 0
    assert len(history.list("demo")) == 2


def test_the_check_without_any_chat_folder_removes_nothing(root, clock):
    assert Api(assistant_history_days=30)._assistant_expire_history() == 0
    assert not root.exists()


def test_the_setter_validates_and_saves():
    api = Api()
    assert "assistant_history_days" not in api.settings
    for days in (30, 1, 3650, 0):
        assert api.assistant_set_history_days(days) == days
        assert api.settings == {"region": "us-west-2", "assistant_history_days": days}

    api.assistant_set_history_days(90)
    for bad in (-1, 3651, 10**9, "30", "soon", "", None, 30.5, 30.0, True, False, [30], {"days": 30}, float("nan")):
        with pytest.raises(ValueError, match=r"^Give a number of days between 1 and 3650, or turn it off\.$"):
            api.assistant_set_history_days(bad)
        assert api.settings["assistant_history_days"] == 90             # what was saved stays


# ---- the app's start -----------------------------------------------------------------------------------------------

@pytest.fixture
def app(tmp_path, monkeypatch):
    """desktop/app.py with its files in a temporary folder. It needs pywebview only to open a window, so
    where that is not installed an empty module stands in for it while the test runs."""
    try:
        importlib.import_module("webview")
        stood_in = False
    except ImportError:
        stood_in = True
        monkeypatch.setitem(sys.modules, "webview", types.ModuleType("webview"))
    app = importlib.import_module("desktop.app")
    monkeypatch.setattr(app, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(app.Api, "_setup_resume", lambda self: None)
    yield app
    if stood_in:                                                        # no later import finds one built on the stand-in
        sys.modules.pop("desktop.app", None)
        vars(sys.modules["desktop"]).pop("app", None)


def test_the_app_checks_once_when_it_starts_off_the_calling_thread(app, monkeypatch):
    calls, done = [], threading.Event()

    def check(self):
        calls.append(threading.current_thread())
        done.set()
        return 0

    monkeypatch.setattr(app.Api, "_assistant_expire_history", check)
    api = app.Api()
    assert done.wait(5)
    assert len(calls) == 1 and calls[0] is not threading.current_thread() and calls[0].daemon
    api.get_settings(), api._config()                                   # nothing else runs it
    calls[0].join(5)
    assert len(calls) == 1


def test_a_check_that_fails_does_not_stop_the_app_from_starting(app, monkeypatch):
    ran, unhandled = threading.Event(), []

    def check(self):
        ran.set()
        raise OSError("the disk is gone")

    monkeypatch.setattr(app.Api, "_assistant_expire_history", check)
    monkeypatch.setattr(threading, "excepthook", lambda args: unhandled.append(args))
    before = set(threading.enumerate())
    api = app.Api()
    assert ran.wait(5)
    for thread in set(threading.enumerate()) - before:
        thread.join(5)
    assert unhandled == []
    assert api.get_settings()["region"] == "us-west-2"                  # the app is there and answers


def test_the_app_removes_what_the_saved_setting_says_when_it_starts(app, history, root, clock, monkeypatch):
    old, recent, live = archive(history, 31), archive(history, 29), current(root, 5000)
    app.CONFIG_FILE.write_text(json.dumps({"region": "us-west-2", "assistant_history_days": 30}))
    before = set(threading.enumerate())
    app.Api()
    for thread in set(threading.enumerate()) - before:
        thread.join(5)
    assert not old.exists() and not old.with_suffix(".images").exists()
    assert recent.exists() and live.exists()
