"""The desktop app's factory API, against the mocked table."""

import json
import time
from pathlib import Path

import pytest

from desktop.factory_api import FactoryApi
from factory import store, sync
from factory.config import DEFAULTS, project_setting

OUTPUTS = {"WebhookUrl": "https://hooks.example/webhook/", "WebhookSecretId": "cloudagent/factory/webhook-secret",
           "TableName": "factory-test", "DashboardUrl": "https://console.example/dash"}


@pytest.fixture
def api(project, tracker, monkeypatch):
    monkeypatch.setattr(FactoryApi, "_factory", lambda self: OUTPUTS)
    return FactoryApi()


def test_overview_reports_an_undeployed_factory_instead_of_raising(table, monkeypatch):
    def missing(self):
        raise RuntimeError("The factory isn't deployed in us-west-2 yet")
    monkeypatch.setattr(FactoryApi, "_factory", missing)
    overview = FactoryApi().factory_overview()
    assert overview["connected"] is False and "isn't deployed" in overview["error"]


def test_connecting_a_project_validates_and_reports_the_tracker(api, tracker):
    tracker.add(1, "Add login")
    with pytest.raises(ValueError, match="GitHub URL"):
        api.factory_save_project({"id": "web", "repo_url": "git@github.com:acme/web.git"})
    with pytest.raises(ValueError, match="short name"):
        api.factory_save_project({"id": "My Web App", "repo_url": "https://github.com/acme/web"})
    with pytest.raises(ValueError, match="Jira tracker needs"):
        api.factory_save_project({"id": "web", "repo_url": "https://github.com/acme/web", "tracker_type": "jira"})
    with pytest.raises(ValueError, match="name=command"):
        api.factory_save_project({"id": "web", "repo_url": "https://github.com/acme/web", "checks": "make test"})
    with pytest.raises(ValueError, match="between 1 and 20"):
        api.factory_save_project({"id": "web", "repo_url": "https://github.com/acme/web", "max_agents": "99"})

    result = api.factory_save_project({
        "id": "web", "repo_url": "https://github.com/acme/web/", "max_agents": "4", "new": True,
        "checks": "lint=ruff check .\ntest = make test", "setup": "make deps\n", "auto_approve_plans": True})
    assert result["created"] and result["waiting"] == 1 and result["webhook"] is None
    web = store.get_project("web")
    assert web["repo_url"] == "https://github.com/acme/web" and web["max_agents"] == 4 and web["auto_approve_plans"] is True
    assert web["checks"] == [{"name": "lint", "command": "ruff check ."}, {"name": "test", "command": "make test"}]
    assert web["setup"] == ["make deps"]
    # Merging finished pull requests without a person is off unless the form turns it on.
    assert web["auto_merge"] is False and result["project"]["auto_merge"] is False
    form = {"id": "web", "repo_url": "https://github.com/acme/web", "auto_merge": True}
    assert api.factory_save_project(form)["project"]["auto_merge"] is True and store.get_project("web")["auto_merge"] is True
    assert api.factory_save_project({**form, "auto_merge": False})["project"]["auto_merge"] is False

    with pytest.raises(ValueError, match="already exists"):
        api.factory_save_project({"id": "web", "repo_url": "https://github.com/acme/web", "new": True})
    # Editing keeps what the form doesn't send and clears what it empties.
    api.factory_save_project({"id": "web", "repo_url": "https://github.com/acme/web", "checks": "", "review": False})
    web = store.get_project("web")
    assert "checks" not in web and web["review"] is False and web["max_agents"] == 4


def test_caching_dependencies_is_on_unless_the_form_turns_it_off_and_a_save_keeps_what_a_sandbox_recorded(api):
    assert DEFAULTS["cache_dependencies"] is True and project_setting({}, "cache_dependencies") is True
    form = {"id": "web", "repo_url": "https://github.com/acme/web"}
    created = api.factory_save_project({**form, "new": True})["project"]
    assert created["cache_dependencies"] is True and store.get_project("web")["cache_dependencies"] is True
    # A project connected before the setting existed has nothing stored: the default shows.
    assert "cache_dependencies" not in store.get_project("demo")
    assert next(p for p in api.factory_overview()["projects"] if p["id"] == "demo")["cache_dependencies"] is True

    off = api.factory_save_project({**form, "cache_dependencies": False})["project"]
    assert off["cache_dependencies"] is False and store.get_project("web")["cache_dependencies"] is False
    assert next(p for p in api.factory_overview()["projects"] if p["id"] == "web")["cache_dependencies"] is False
    # Not in the form: on, like the reviewer.
    assert api.factory_save_project(form)["project"]["cache_dependencies"] is True
    assert store.get_project("web")["cache_dependencies"] is True

    # What a sandbox records about the cache on the project is not the form's to drop.
    cache = {"key": "deps/web/abc123.tar.zst", "lock": "abc123"}
    store.update_project("web", deps_cache=cache)
    api.factory_save_project({**form, "cache_dependencies": False, "max_agents": "2"})
    web = store.get_project("web")
    assert web["deps_cache"] == cache and web["cache_dependencies"] is False and web["max_agents"] == 2


def test_board_shows_queue_state_and_what_blocks_it(api, tracker):
    tracker.add(1, "Add login", "Sign people in.")
    tracker.add(2, "Add users table")
    tracker.block(1, by=2)
    sync.sync_project(store.get_project("demo"))
    store.claim_item("demo", "2", "session-1")
    store.acquire_slot("demo", 2, "session-1")

    overview = api.factory_overview()
    demo = overview["projects"][0]
    assert overview["connected"] and not overview["paused"]
    assert (demo["busy"], demo["max_agents"], demo["counts"]["READY"], demo["counts"]["CLAIMED"]) == (1, 2, 1, 1)
    assert [w["item_id"] for w in overview["working"]] == ["2"]

    board = api.factory_board("demo")
    by_id = {i["item_id"]: i for i in board["items"]}
    assert by_id["1"]["blocked_by"] == ["2"] and by_id["2"]["status"] == "CLAIMED"
    assert isinstance(by_id["1"]["created_at"], (int, float)) and "body" not in by_id["1"]

    item = api.factory_item("demo", "1")
    assert item["body"] == "Sign people in." and item["deps_detail"][0]["title"] == "Add users table"
    assert item["events"][0]["kind"] == "queued" and item["artifacts"] == []
    assert api.factory_activity("demo")[0]["title"] in ("Add login", "Add users table")
    with pytest.raises(KeyError):
        api.factory_item("demo", "404")


def _on_board(api, item_id):
    return next(i for i in api.factory_board("demo")["items"] if i["item_id"] == item_id)


def test_the_board_and_the_panel_name_the_branch_a_finished_blocker_was_merged_into_while_an_item_waits_for_it(api, tracker):
    tracker.add(1, "Try the new parser", labels=("factory", "base:try-x"))
    tracker.add(2, "Use the parser")                               # no target: the project's base branch, main
    tracker.add(3, "Tidy the parser", labels=("factory", "base:try-x"))
    tracker.add(4, "Document the parser")
    for waiting in (2, 3):
        tracker.block(waiting, by=1)
    tracker.block(2, by=4)
    sync.sync_project(store.get_project("demo"))
    store.update_unlocked("demo", "3", (store.READY,), target_branch="try-x")
    store.update_unlocked("demo", "4", (store.READY,), status=store.DONE, merged=True)
    assert store.update_unlocked("demo", "1", (store.READY,), status=store.DONE, merged=True, target_branch="try-x")

    held = _on_board(api, "2")
    assert held["blocked_by"] == ["1"] and held["blocked_on"] == {"1": "try-x"}   # 4 was merged into main: not waited for
    assert (_on_board(api, "3")["blocked_by"], _on_board(api, "3")["blocked_on"]) == ([], {})   # on try-x itself
    assert _on_board(api, "1")["blocked_on"] == {}                # only an item that waits says so
    panel = api.factory_item("demo", "2")
    assert panel["blocked_by"] == ["1"] and panel["blocked_on"] == {"1": "try-x"}
    assert panel["deps_detail"] == [
        {"item_id": "1", "title": "Try the new parser", "status": "DONE", "url": "https://t/1", "open": None, "landed_on": "try-x"},
        {"item_id": "4", "title": "Document the parser", "status": "DONE", "url": "https://t/4", "open": None}]
    assert [view["blocked_on"] for view in api.factory_done("demo")] == [{}, {}]   # without the project's items: nothing to say

    # The dispatcher found the work on main too (try-x was merged into it): nothing holds the item any more.
    store.update_unlocked("demo", "1", (store.DONE,), landed_on=["main"])
    landed = _on_board(api, "2")
    assert landed["blocked_by"] == [] and landed["blocked_on"] == {}
    panel = api.factory_item("demo", "2")
    assert panel["blocked_by"] == [] and panel["blocked_on"] == {}
    assert [row.get("landed_on") for row in panel["deps_detail"]] == [None, None]


def test_a_blocker_merged_into_the_projects_base_holds_an_item_that_targets_another_branch(api, tracker):
    store.update_project("demo", base_branch="develop")
    tracker.add(1, "Add users table")
    tracker.add(2, "Try the new parser", labels=("factory", "base:try-x"))
    tracker.add(3, "Labelled with the base itself", labels=("factory", "base:develop"))
    tracker.add(4, "Add sessions")
    for waiting in (2, 3, 4):
        tracker.block(waiting, by=1)
    tracker.block(2, by=4)
    sync.sync_project(store.get_project("demo"))
    store.update_unlocked("demo", "2", (store.READY,), target_branch="try-x")
    store.update_unlocked("demo", "3", (store.READY,), target_branch="develop")
    store.update_unlocked("demo", "1", (store.READY,), status=store.DONE, merged=True)

    # The blocker has no target of its own: where it was merged is the project's base branch, by that branch's name.
    assert (_on_board(api, "2")["blocked_by"], _on_board(api, "2")["blocked_on"]) == (["1", "4"], {"1": "develop"})
    assert [row.get("landed_on") for row in api.factory_item("demo", "2")["deps_detail"]] == ["develop", None]   # 4 is not finished
    for same in ("3", "4"):                                      # the base named by a label, and the base by default
        assert (_on_board(api, same)["blocked_by"], _on_board(api, same)["blocked_on"]) == ([], {})

    # A blocker closed by hand was merged nowhere: it is finished for every branch.
    store.update_unlocked("demo", "1", (store.DONE,), merged=False)
    assert (_on_board(api, "2")["blocked_by"], _on_board(api, "2")["blocked_on"]) == (["4"], {})


def test_the_board_and_the_panel_carry_an_items_target_branch_and_what_is_wrong_with_its_label(api, tracker):
    tracker.add(1, "Try the new parser", labels=("factory", "base:try-x"))
    tracker.add(2, "Two targets", labels=("factory", "base:a", "base:b"))
    tracker.add(3, "Plain task")
    sync.sync_project(store.get_project("demo"))
    reason = "It has two target labels (base:a, base:b). Keep one."
    store.update_unlocked("demo", "1", (store.READY,), target_branch="try-x")
    store.update_unlocked("demo", "2", (store.READY,), target_error=reason)

    on_board = {i["item_id"]: i for i in api.factory_board("demo")["items"]}
    assert (on_board["1"]["target_branch"], on_board["1"]["target_error"]) == ("try-x", None)
    assert (on_board["2"]["target_branch"], on_board["2"]["target_error"]) == (None, reason)
    assert (on_board["3"]["target_branch"], on_board["3"]["target_error"]) == (None, None)   # the keys are there, empty

    in_panel = {item_id: api.factory_item("demo", item_id) for item_id in ("1", "2", "3")}
    assert (in_panel["1"]["target_branch"], in_panel["1"]["target_error"]) == ("try-x", None)
    assert (in_panel["2"]["target_branch"], in_panel["2"]["target_error"]) == (None, reason)
    assert (in_panel["3"]["target_branch"], in_panel["3"]["target_error"]) == (None, None)


def test_the_board_and_the_panel_show_every_unfinished_dependency_item_or_not_until_its_issue_is_closed(api, tracker):
    tracker.add(1, "Add login")
    tracker.add(2, "Add users table")
    tracker.add(3, "Pick a session store", labels=[])             # an issue nobody handed to the agents
    tracker.add_outside("acme/other#9", "Ship the auth service")  # outside what this tracker lists: another repository
    for blocking in (2, 3, "acme/other#9"):
        tracker.block(1, by=blocking)
    sync.sync_project(store.get_project("demo"))

    def waiting():
        return next(i for i in api.factory_board("demo")["items"] if i["item_id"] == "1")["blocked_by"]

    assert waiting() == ["2", "3", "acme/other#9"]
    item = api.factory_item("demo", "1")
    assert item["blocked_by"] == ["2", "3", "acme/other#9"]
    assert item["deps_detail"] == [
        {"item_id": "2", "title": "Add users table", "status": "READY", "url": "https://t/2", "open": None},
        {"item_id": "3", "title": "Pick a session store", "status": None, "url": "https://t/3", "open": True},
        {"item_id": "acme/other#9", "title": "Ship the auth service", "status": None,
         "url": "https://elsewhere/acme/other#9", "open": True}]

    # Closed in the tracker: the board shows what the last sync read, so they go once one has run.
    tracker.issues["3"].open = False
    assert waiting() == ["2", "3", "acme/other#9"]
    sync.sync_project(store.get_project("demo"))
    assert waiting() == ["2", "acme/other#9"]
    tracker.outside["acme/other#9"].open = False
    sync.sync_project(store.get_project("demo"))
    assert waiting() == ["2"]
    rows = {d["item_id"]: d for d in api.factory_item("demo", "1")["deps_detail"]}
    assert [(rows[d]["title"], rows[d]["url"], rows[d]["open"]) for d in ("3", "acme/other#9")] == [
        ("Pick a session store", "https://t/3", False), ("Ship the auth service", "https://elsewhere/acme/other#9", False)]

    # Reopened: it holds the item again. And one whose state was never read is not taken to be closed.
    tracker.outside["acme/other#9"].open = True
    sync.sync_project(store.get_project("demo"))
    assert waiting() == ["2", "acme/other#9"]
    store.upsert_item("demo", "7", {"title": "Stored before states were kept", "deps": ["8"]})
    old = api.factory_item("demo", "7")
    assert old["blocked_by"] == ["8"]
    assert old["deps_detail"] == [{"item_id": "8", "title": "", "status": None, "url": "", "open": None}]


def test_an_issue_handed_over_waits_for_what_the_tracker_links_it_to_from_the_start(api, tracker, monkeypatch):
    tracker.add(1, "Add users table")
    tracker.add(2, "Add login", labels=[])
    tracker.add(3, "Add logout", labels=[])
    tracker.block(2, by=1)
    api.factory_hand_off("demo", "2")
    assert store.get_item("demo", "2")["deps"] == ["1"]           # read from the tracker's link, before any sync
    assert store.get_project("demo")["deps_linked_at"]

    # Links that can't be read just now: the issue has its label, and waits for a sync to put it on the board.
    read = tracker.blocked_by
    monkeypatch.setattr(tracker, "blocked_by", lambda issue: (_ for _ in ()).throw(TimeoutError("timed out")))
    api.factory_hand_off("demo", "3")
    made = api.factory_create_issue("demo", "Add a profile page")
    assert "factory" in tracker.issues["3"].labels and store.get_item("demo", "3") is None
    assert made["item_id"] in tracker.issues and store.get_item("demo", made["item_id"]) is None
    monkeypatch.setattr(tracker, "blocked_by", read)
    assert sync.sync_project(store.get_project("demo"), tracker)["new"] == 3
    assert store.get_item("demo", "3")["status"] == store.READY


def test_the_board_keeps_the_five_newest_finished_items_and_the_rest_are_listed_in_full(api, tracker, monkeypatch):
    real = store._iso

    def finish(item_id, day, status=store.DONE, **attrs):
        store.upsert_item("demo", item_id, {"title": f"Task {item_id}"})
        monkeypatch.setattr(store, "_iso", lambda ts=None: f"2031-03-{day:02d}T00:00:00Z")
        assert store.update_unlocked("demo", item_id, (store.READY,), status=status, **attrs)
        monkeypatch.setattr(store, "_iso", real)

    def on_board():
        board = api.factory_board("demo")
        return sorted(i["item_id"] for i in board["items"] if i["status"] != "READY"), board["hidden_done"]

    store.upsert_item("demo", "9", {"title": "Still queued"})
    for day, item_id in enumerate(("3", "1", "5", "4", "2"), start=1):          # merged in this order, one a day
        finish(item_id, day, pr_number=40 + int(item_id))
    assert on_board() == (["1", "2", "3", "4", "5"], 0)                         # five or fewer: all of them, nothing hidden
    assert [i["item_id"] for i in api.factory_done("demo")] == ["2", "4", "5", "1", "3"]

    finish("7", 6, pr_number=47)
    finish("6", 7)
    assert on_board() == (["2", "4", "5", "6", "7"], 2)                         # the five newest; the two oldest are hidden
    assert "9" in [i["item_id"] for i in api.factory_board("demo")["items"]]    # the other columns are untouched
    done = api.factory_done("demo")
    assert [i["item_id"] for i in done] == ["6", "7", "2", "4", "5", "1", "3"]  # every one of them, newest first
    assert (done[1]["status"], done[1]["pr_number"], done[1]["title"]) == ("DONE", 47, "Task 7") and done[0]["pr_number"] is None
    assert done[0]["updated_at"] > done[1]["updated_at"] and "body" not in done[0]

    # A cancelled item goes back to the Backlog column when the tracker lists one: it isn't finished work.
    finish("8", 8, status=store.CANCELLED)
    assert "8" not in [i["item_id"] for i in api.factory_done("demo")] and api.factory_board("demo")["hidden_done"] == 2
    # Without a backlog it sits in the Done column, and the cap covers the column as a whole.
    store.update_project("demo", tracker={"type": "other"})
    assert on_board() == (["2", "4", "6", "7", "8"], 3)
    assert [(i["item_id"], i["status"]) for i in api.factory_done("demo")][:2] == [("8", "CANCELLED"), ("6", "DONE")]
    with pytest.raises(KeyError):
        api.factory_done("nope")


def test_filing_and_steering_items(api, tracker):
    made = api.factory_create_issue("demo", "  Checkout PRD ", "Let people pay.", prd=True)
    issue = tracker.issues[made["item_id"]]
    assert issue.title == "Checkout PRD" and issue.labels == ["factory", "prd"]
    assert store.get_item("demo", made["item_id"])["kind"] == "prd"       # queued without waiting for a poll
    with pytest.raises(ValueError):
        api.factory_create_issue("demo", "   ")

    task = api.factory_create_issue("demo", "Fix typo")["item_id"]
    with pytest.raises(RuntimeError, match="failed or cancelled"):
        api.factory_retry("demo", task)
    api.factory_cancel("demo", task)
    assert store.get_item("demo", task)["status"] == store.CANCELLED
    # Cancelling takes the issue back from the agents: still open, no trigger label,
    # so a sync leaves it cancelled and it shows in the backlog again.
    assert tracker.issues[task].open and "factory" not in tracker.issues[task].labels
    sync.sync_project(store.get_project("demo"), tracker)
    assert store.get_item("demo", task)["status"] == store.CANCELLED
    tracker.list_backlog = lambda label, limit=100: [i for i in tracker.issues.values() if i.open and label not in i.labels]
    assert task in [i["id"] for i in api.factory_backlog("demo", True)["issues"]]
    api.factory_hand_off("demo", task)
    assert store.get_item("demo", task)["status"] == store.READY and "factory" in tracker.issues[task].labels
    api.factory_cancel("demo", task)
    api.factory_retry("demo", task)
    assert store.get_item("demo", task)["status"] == store.READY and "factory" in tracker.issues[task].labels
    sync.sync_project(store.get_project("demo"), tracker)
    assert store.get_item("demo", task)["status"] == store.READY

    with pytest.raises(RuntimeError, match="in review"):
        api.factory_fix("demo", task, "use tabs")
    store.update_unlocked("demo", task, (store.READY,), status=store.IN_REVIEW, branch="factory/x", pr_number=7)
    with pytest.raises(ValueError):
        api.factory_fix("demo", task, "  ")
    api.factory_fix("demo", task, "use tabs")
    reworked = store.get_item("demo", task)
    assert reworked["status"] == store.READY and reworked["rework"]["feedback"] == "use tabs"
    assert api.factory_item("demo", task)["rework"] == {"source": "desktop app", "feedback": "use tabs"}

    with pytest.raises(RuntimeError, match="planned PRD"):
        api.factory_approve("demo", task)


@pytest.fixture
def created_with(tracker, monkeypatch):
    """The labels of every `create_issue` call the tracker got."""
    calls, create = [], tracker.create_issue

    def create_issue(title, body, labels, parent_id=None):
        calls.append(list(labels))
        return create(title, body, labels, parent_id=parent_id)

    monkeypatch.setattr(tracker, "create_issue", create_issue)
    return calls


def test_an_issue_filed_with_dependencies_is_created_then_linked_then_labelled_and_queued_waiting_for_them(api, tracker, created_with):
    tracker.add(2, "Add users table")
    tracker.add(3, "Add sessions")
    body = "Sign people in.\n\n### Acceptance criteria\n- [ ] A person can log in"
    made = api.factory_create_issue("demo", "Add login", body, False, True, ["2", "3"])
    new = made["item_id"]
    # Created with no trigger label, linked, and only then labelled: no agent can pick it up before it is linked.
    assert created_with == [[]]
    assert tracker.log == [("create", new), ("link", new, "2"), ("link", new, "3"), ("label", new, "factory")]
    assert tracker.links[new] == ["2", "3"] and tracker.issues[new].labels == ["factory"]
    assert tracker.issues[new].body == body                               # nothing about what it waits for is written there
    item = store.get_item("demo", new)
    assert item["status"] == store.READY and item["deps"] == ["2", "3"] and item["body"] == body
    assert made == {"item_id": new, "url": tracker.issues[new].url, "queued": True, "linked": ["2", "3"], "unlinked": [],
                    "refused": ""}

    # A PRD keeps its label from creation; ids may be numbers, and one named twice or left blank counts once or not at all.
    prd = api.factory_create_issue("demo", "Accounts", "Spec", prd=True, depends_on=[2, " 2 ", ""])
    assert created_with[1] == ["prd"] and tracker.issues[prd["item_id"]].labels == ["prd", "factory"]
    assert prd["linked"] == ["2"] and store.get_item("demo", prd["item_id"])["deps"] == ["2"]
    with pytest.raises(ValueError, match="list of issue ids"):
        api.factory_create_issue("demo", "Add logout", depends_on="23")
    assert len(created_with) == 2


def test_an_issue_filed_without_dependencies_is_created_with_its_labels_in_one_step(api, tracker, created_with):
    made = api.factory_create_issue("demo", "Fix typo", "In the footer.")
    assert created_with == [["factory"]] and tracker.log == [("create", made["item_id"])]
    assert made == {"item_id": made["item_id"], "url": tracker.issues[made["item_id"]].url, "queued": True, "linked": [],
                    "unlinked": [], "refused": ""}
    assert store.get_item("demo", made["item_id"])["deps"] == []
    assert api.factory_create_issue("demo", "Someday", queue=False, depends_on=[])["queued"] is False


def test_an_issue_missing_one_of_its_links_stays_filed_and_is_not_handed_to_the_agents(api, tracker):
    tracker.add(2, "Add users table")
    tracker.add(3, "Add sessions")
    tracker.link_errors["3"] = "the token may not link issues"
    made = api.factory_create_issue("demo", "Add login", "Sign people in.", depends_on=["2", "3"])
    new = made["item_id"]
    assert tracker.issues[new].open and tracker.issues[new].labels == []     # filed, with nothing for an agent to pick it up by
    assert tracker.log == [("create", new), ("link", new, "2")] and tracker.links[new] == ["2"]
    assert store.get_item("demo", new) is None
    assert made["queued"] is False and made["linked"] == ["2"]
    assert made["unlinked"] == [{"id": "3", "reason": "the token may not link issues"}]
    assert sync.sync_project(store.get_project("demo"), tracker)["new"] == 2 and store.get_item("demo", new) is None

    # A tracker that has no dependency links at all: the same, with its reason for each.
    tracker.can_depend = False
    made = api.factory_create_issue("demo", "Add logout", "", prd=True, depends_on=["2"])
    assert tracker.issues[made["item_id"]].labels == ["prd"] and store.get_item("demo", made["item_id"]) is None
    assert (made["queued"], made["linked"]) == (False, [])
    assert made["unlinked"] == [{"id": "2", "reason": "fake doesn't support dependencies"}]


def test_an_issue_filed_for_the_backlog_with_dependencies_has_its_links_and_no_trigger_label(api, tracker):
    tracker.add(2, "Add users table")
    made = api.factory_create_issue("demo", "Add login", "Sign people in.", prd=True, queue=False, depends_on=["2", "9"])
    new = made["item_id"]
    assert tracker.links[new] == ["2"] and tracker.issues[new].labels == ["prd"]
    assert tracker.log == [("create", new), ("link", new, "2")] and store.get_item("demo", new) is None
    assert (made["queued"], made["linked"], made["refused"]) == (False, ["2"], "")
    assert made["unlinked"] == [{"id": "9", "reason": "there is no issue #9"}]
    # Handed over later, it waits for what it was linked to when it was filed.
    api.factory_hand_off("demo", new)
    assert store.get_item("demo", new)["deps"] == ["2"]


def test_an_issue_filed_for_a_target_branch_carries_its_base_label_from_creation(api, tracker, created_with):
    made = api.factory_create_issue("demo", "Title", "Body", False, True, None, "try-x")
    new = made["item_id"]
    assert created_with == [["factory", "base:try-x"]] and tracker.log == [("create", new)]
    assert tracker.issues[new].labels == ["factory", "base:try-x"] and tracker.issues[new].body == "Body"
    assert made == {"item_id": new, "url": tracker.issues[new].url, "queued": True, "linked": [], "unlinked": [], "refused": ""}
    assert store.get_item("demo", new)["status"] == store.READY

    # A PRD carries its own label too, and the name is stripped.
    prd = api.factory_create_issue("demo", "Accounts", "Spec", prd=True, target_branch="  try-x ")
    assert created_with[1] == ["factory", "prd", "base:try-x"]
    assert tracker.issues[prd["item_id"]].labels == ["factory", "prd", "base:try-x"]

    # For the backlog: the label, and nothing that hands it over. The project's own base branch is labelled as asked.
    base = store.get_project("demo").get("base_branch") or "main"
    kept = api.factory_create_issue("demo", "Someday", queue=False, target_branch=base)
    assert created_with[2] == [f"base:{base}"] and kept["queued"] is False and store.get_item("demo", kept["item_id"]) is None


def test_an_issue_filed_with_dependencies_for_a_target_branch_has_its_base_label_before_the_trigger_label(api, tracker, created_with):
    tracker.add(2, "Add users table")
    made = api.factory_create_issue("demo", "Add login", "Sign people in.", False, True, ["2"], "try-x")
    new = made["item_id"]
    assert created_with == [["base:try-x"]]
    assert tracker.log == [("create", new), ("link", new, "2"), ("label", new, "factory")]
    assert tracker.issues[new].labels == ["base:try-x", "factory"] and tracker.links[new] == ["2"]
    assert (made["queued"], made["linked"], made["unlinked"]) == (True, ["2"], [])

    prd = api.factory_create_issue("demo", "Accounts", "Spec", prd=True, depends_on=["2"], target_branch="release/1.x")
    assert created_with[1] == ["prd", "base:release/1.x"]
    assert tracker.issues[prd["item_id"]].labels == ["prd", "base:release/1.x", "factory"]


@pytest.mark.parametrize("blank", ["", "   ", "\t\n", None])
def test_an_issue_filed_with_no_target_branch_has_the_labels_it_always_had(api, tracker, created_with, blank):
    tracker.add(2, "Add users table")
    plain = api.factory_create_issue("demo", "Fix typo", "In the footer.", False, True, None, blank)
    assert created_with == [["factory"]] and tracker.log == [("create", plain["item_id"])]
    assert tracker.issues[plain["item_id"]].body == "In the footer."
    waits = api.factory_create_issue("demo", "Accounts", "Spec", True, True, ["2"], blank)
    new = waits["item_id"]
    assert created_with[1] == ["prd"] and tracker.issues[new].labels == ["prd", "factory"]
    assert tracker.log[1:] == [("create", new), ("link", new, "2"), ("label", new, "factory")]


@pytest.mark.parametrize("name", ["a b", "-x", "HEAD", "a..b", "x.lock", "base:x", 7])
def test_an_issue_filed_for_an_invalid_target_branch_is_refused_before_anything_is_filed(api, tracker, created_with, name):
    tracker.add(2, "Add users table")
    with pytest.raises(ValueError) as refused:
        api.factory_create_issue("demo", "Title", "Body", False, True, ["2"], name)
    assert str(refused.value) == f"'{name}' is not a valid branch name."
    with pytest.raises(ValueError, match="not a valid branch name"):
        api.factory_create_issue("demo", "Title", target_branch=name)
    assert created_with == [] and tracker.log == [] and list(tracker.issues) == ["2"]


def test_a_new_issue_goes_on_the_board_from_a_read_made_after_its_links_were_set(api, tracker, monkeypatch):
    """Adapters answer `blocked_by` from what the read of an issue carried, and the read `create_issue`
    returns was made before the links: queued from it, the item would wait for nothing."""
    import dataclasses
    tracker.add(2, "Add users table")
    create, get, links = tracker.create_issue, tracker.get_issue, tracker.blocked_by
    monkeypatch.setattr(tracker, "create_issue", lambda *a, **k: dataclasses.replace(create(*a, **k), blockers=[]))
    monkeypatch.setattr(tracker, "get_issue", lambda issue_id: dataclasses.replace(get(issue_id), blockers=links(get(issue_id))))
    monkeypatch.setattr(tracker, "blocked_by", lambda issue: issue.blockers)
    made = api.factory_create_issue("demo", "Add login", depends_on=["2"])
    assert made["queued"] and store.get_item("demo", made["item_id"])["deps"] == ["2"]

    # When that read fails the issue is filed, linked and labelled all the same: the next sync puts it on the board.
    def get_issue(issue_id):
        if ("label", str(issue_id), "factory") in tracker.log:      # the read made once it is linked and labelled
            raise TimeoutError("timed out")
        return get(issue_id)

    monkeypatch.setattr(tracker, "get_issue", get_issue)
    later = api.factory_create_issue("demo", "Add logout", depends_on=["2"])
    assert later["queued"] and later["linked"] == ["2"] and tracker.issues[later["item_id"]].labels == ["factory"]
    assert store.get_item("demo", later["item_id"]) is None
    monkeypatch.setattr(tracker, "blocked_by", links)
    sync.sync_project(store.get_project("demo"), tracker)
    assert store.get_item("demo", later["item_id"])["deps"] == ["2"]


def test_a_trigger_label_the_tracker_refuses_after_linking_is_reported_and_nothing_is_queued(api, tracker, monkeypatch):
    tracker.add(2, "Add users table")

    def add_label(issue_id, label):
        raise PermissionError("the token may not label issues")

    monkeypatch.setattr(tracker, "add_label", add_label)
    made = api.factory_create_issue("demo", "Add login", depends_on=["2"])
    assert tracker.issues[made["item_id"]].labels == [] and store.get_item("demo", made["item_id"]) is None
    assert (made["queued"], made["linked"], made["unlinked"]) == (False, ["2"], [])
    assert made["refused"] == "PermissionError: the token may not label issues"


def test_project_views_say_whether_the_tracker_links_issues_without_asking_it(api, tracker, monkeypatch):
    from factory import trackers
    store.put_project({"id": "ops", "repo_url": "https://github.com/acme/ops",
                       "tracker": {"type": "jira", "base_url": "https://acme.atlassian.net", "project_key": "OPS"}})
    store.put_project({"id": "app", "repo_url": "https://github.com/acme/app", "tracker": {"type": "linear", "team_key": "APP"}})
    store.put_project({"id": "old", "repo_url": "https://github.com/acme/old"})          # no tracker recorded: GitHub
    monkeypatch.setattr(trackers, "for_project", lambda project: pytest.fail("the views must not build a tracker"))

    seen = {p["id"]: (p["tracker_type"], p["can_depend"]) for p in api.factory_overview()["projects"]}
    assert seen == {"demo": ("github", True), "ops": ("jira", True), "app": ("linear", True), "old": ("github", True)}
    assert [api.factory_board(pid)["project"]["can_depend"] for pid in ("demo", "ops", "app", "old")] == [True] * 4

    # It is the adapter's class that says so: one without dependency links, or a type nothing is registered for, says no.
    monkeypatch.setattr(trackers.TRACKERS["jira"], "can_depend", False)
    assert FactoryApi._project_view(store.get_project("ops"))["can_depend"] is False
    assert FactoryApi._project_view({"id": "x", "tracker": {"type": "trello"}})["can_depend"] is False


def test_pausing_and_removing(api, tracker):
    api.factory_pause("demo", True)
    assert api.factory_overview()["projects"][0]["paused"] is True
    api.factory_pause(None, True)
    assert api.factory_overview()["paused"] is True
    api.factory_pause(None, False)
    api.factory_pause("demo", False)

    tracker.add(3, "Busy")
    sync.sync_project(store.get_project("demo"))
    store.claim_item("demo", "3", "session-1")
    with pytest.raises(RuntimeError, match="1 agent"):
        api.factory_remove_project("demo")
    api.factory_remove_project("demo", True)
    assert store.get_project("demo") is None
    with pytest.raises(KeyError):
        api.factory_board("demo")


def test_removing_a_project_leaves_its_chat_conversations_on_this_mac(api, tmp_path, monkeypatch):
    """The chat's files under ~/.cloudagent/assistant/ are deleted only by assistant_forget_project, which the
    app calls after the removal when the person ticked the dialog's box (tests/test_desktop_assistant_history.py)."""
    from cli import sessions
    from desktop import assistant_api
    from desktop.chat_history import LocalHistory

    chats = tmp_path / ".cloudagent" / "assistant"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sessions, "STATE_DIR", tmp_path / ".cloudagent")
    monkeypatch.setattr(assistant_api, "CHATS", chats)
    monkeypatch.setattr(assistant_api, "WORKSPACES", tmp_path / ".cloudagent" / "workspaces")
    said = [{"type": "user", "text": "how does a piece drop?", "at": 1.0}, {"type": "text", "text": "One row each tick.", "at": 2.0}]
    record = {"title": "how does a piece drop?", "created_at": 1.0, "active_at": 2.0, "messages": [], "events": said, "usage": {}}
    for name in ("demo.json", "demo/items/3.json"):                         # the current conversations: the project's, an item's
        (chats / name).parent.mkdir(parents=True, exist_ok=True)
        (chats / name).write_text(json.dumps({**record, "id": "a" * 32}))
    (chats / "demo.images").mkdir()
    (chats / "demo.images" / "board.png").write_bytes(b"png")
    (chats / "demo" / "project-p1.log").write_text("serving")               # a background command's log
    shots = tmp_path / "shots"
    shots.mkdir()
    (shots / "board.png").write_bytes(b"png")
    history = LocalHistory(chats)                                           # and the archived ones, with a screenshot
    history.save("demo", "", {**record, "id": "b" * 32}, images=shots)
    history.save("demo", "3", {**record, "id": "c" * 32})
    (tmp_path / ".cloudagent" / "workspaces" / "demo").mkdir(parents=True)

    def on_disk():
        return {str(p.relative_to(tmp_path)): p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}

    before = on_disk()
    assert len([name for name in before if name.startswith(".cloudagent/assistant/") and before[name] is not None]) == 7

    api.factory_remove_project("demo")

    assert store.get_project("demo") is None
    assert on_disk() == before
    assert [c["id"] for c in LocalHistory(chats).list("demo")] == ["b" * 32] and LocalHistory(chats).scopes() == [("demo", ""), ("demo", "3")]


def test_artifact_keys_are_confined_to_the_item(api):
    with pytest.raises(ValueError):
        api.factory_artifact("demo", "1", "runs/other/9/attempt-1/transcript.json")
    with pytest.raises(ValueError):
        api.factory_artifact("demo", "1", "runs/demo/1/../../other/secret")


def test_backlog_lists_unlabelled_issues_and_hands_them_off(api, tracker, monkeypatch):
    tracker.list_backlog = lambda label, limit=100: [i for i in tracker.issues.values() if i.open and label not in i.labels]
    monkeypatch.setattr(FactoryApi, "_factory_backlogs", {})
    tracker.add(1, "Queued already")
    tracker.add(2, "Someday", "Tidy   the\nlogs", labels=())
    tracker.add(3, "Proposed by a plan", labels=("factory:proposed",))
    saved = api.factory_create_issue("demo", "Big feature", "Spec", prd=True, queue=False)
    assert saved["queued"] is False and store.get_item("demo", saved["item_id"]) is None
    assert tracker.issues[saved["item_id"]].labels == ["prd"]

    backlog = api.factory_backlog("demo")
    assert backlog["supported"] and [i["id"] for i in backlog["issues"]] == ["2", saved["item_id"]]
    # The whole description, as written: the panel shows a backlog issue the way it shows any item.
    assert backlog["issues"][0]["body"] == "Tidy   the\nlogs" and backlog["issues"][1]["prd"] is True

    api.factory_hand_off("demo", "2")
    assert "factory" in tracker.issues["2"].labels and store.get_item("demo", "2")["status"] == store.READY
    assert [i["id"] for i in api.factory_backlog("demo")["issues"]] == [saved["item_id"]]     # cache was dropped
    api.factory_hand_off("demo", saved["item_id"])
    assert store.get_item("demo", saved["item_id"])["kind"] == "prd"
    with pytest.raises(KeyError):
        api.factory_hand_off("demo", "999")


def test_see_all_gets_the_whole_backlog_not_only_what_the_column_loaded(api, tracker, monkeypatch):
    asked = []

    def list_backlog(label, limit=3):       # a tracker that lists three issues unless asked for all of them
        asked.append(limit)
        return [i for i in tracker.issues.values() if i.open and label not in i.labels][:limit]

    tracker.list_backlog = list_backlog
    monkeypatch.setattr(FactoryApi, "_factory_backlogs", {})
    for n in range(1, 6):
        tracker.add(n, f"Someday {n}", labels=())

    assert [i["id"] for i in api.factory_backlog("demo")["issues"]] == ["1", "2", "3"]              # the board's column
    assert [i["id"] for i in api.factory_backlog("demo", False, True)["issues"]] == ["1", "2", "3", "4", "5"]
    assert asked == [3, None]
    # Each list is cached on its own: neither answers for the other, and neither asks the tracker again.
    assert len(api.factory_backlog("demo")["issues"]) == 3 and len(api.factory_backlog("demo", full=True)["issues"]) == 5
    assert asked == [3, None]

    api.factory_hand_off("demo", "5")       # an issue the column never loaded: both lists are read again
    assert [i["id"] for i in api.factory_backlog("demo", full=True)["issues"]] == ["1", "2", "3", "4"]
    assert [i["id"] for i in api.factory_backlog("demo")["issues"]] == ["1", "2", "3"]
    assert asked == [3, None, None, 3]
    assert len(api.factory_backlog("demo", True, True)["issues"]) == 4 and asked[-1] is None        # refresh skips the cache


def test_the_board_caps_no_column_but_done(api, tracker):
    """"See all" lists the other columns from the board itself, so the board must carry every item of theirs."""
    for n in range(1, 13):
        tracker.add(n, f"Task {n}")
    sync.sync_project(store.get_project("demo"))
    for n, status in ((1, store.PLANNED), (2, store.IN_REVIEW), (3, store.IN_REVIEW), (4, store.FAILED)):
        assert store.update_unlocked("demo", str(n), (store.READY,), status=status)
    board = api.factory_board("demo")
    assert len(board["items"]) == 12 and board["hidden_done"] == 0
    assert sum(i["status"] == store.READY for i in board["items"]) == 8


def test_backlog_is_unsupported_for_trackers_that_cannot_list(api, monkeypatch):
    monkeypatch.setattr(FactoryApi, "_factory_backlogs", {})
    assert api.factory_backlog("demo") == {"supported": False, "issues": []}


def test_connecting_with_a_new_repo_creates_it_only_after_validation(api, monkeypatch):
    made = []

    def create(self, owner, name, description, private):
        made.append((owner, name, private))
        return {"url": f"https://github.com/{owner}/{name}", "full_name": f"{owner}/{name}", "default_branch": "trunk", "private": private}
    monkeypatch.setattr(FactoryApi, "_create_repo", create)
    form = {"id": "shop", "new": True, "repo_mode": "new", "repo_owner": "acme", "repo_name": "shop", "repo_private": True}
    with pytest.raises(ValueError, match="owner and a name"):
        api.factory_save_project({**form, "repo_name": "bad name!"})
    with pytest.raises(ValueError, match="between 1 and 20"):
        api.factory_save_project({**form, "max_agents": "0"})
    assert made == []
    result = api.factory_save_project(form)
    assert made == [("acme", "shop", True)] and result["repo_created"]["full_name"] == "acme/shop"
    shop = store.get_project("shop")
    assert shop["repo_url"] == "https://github.com/acme/shop" and shop["base_branch"] == "trunk"


def test_closing_an_issue_drops_it_for_good(api, tracker, monkeypatch):
    calls = []
    monkeypatch.setattr("desktop.factory_api.GitHub", lambda repo, token: type("G", (), {"call": lambda self, *a: calls.append(a)})())
    monkeypatch.setattr("desktop.factory_api.secrets.github_token", lambda project=None: "t")
    task = api.factory_create_issue("demo", "Not wanted after all")["item_id"]
    store.update_unlocked("demo", task, (store.READY,), status=store.IN_REVIEW, branch="factory/x", pr_number=7)

    done = api.factory_close_issue("demo", task, True)
    assert done == {"closed": True, "pr_closed": True, "pr_error": ""}
    assert calls == [("PATCH", "/pulls/7", {"state": "closed"})]
    assert not tracker.issues[task].open and "factory" not in tracker.issues[task].labels
    assert store.get_item("demo", task)["status"] == store.CANCELLED
    # A sync leaves it alone: not queued again, and not counted as finished work.
    sync.sync_project(store.get_project("demo"), tracker)
    assert store.get_item("demo", task)["status"] == store.CANCELLED

    # A backlog issue the factory never tracked closes too; one an agent holds does not.
    someday = tracker.add(900, "Someday", labels=())
    api.factory_close_issue("demo", someday.id)
    assert not someday.open and store.get_item("demo", someday.id) is None
    busy = api.factory_create_issue("demo", "In flight")["item_id"]
    store.update_unlocked("demo", busy, (store.READY,), status=store.RUNNING)
    with pytest.raises(RuntimeError, match="working on that item"):
        api.factory_close_issue("demo", busy)
    assert tracker.issues[busy].open


def test_related_repositories_are_validated_and_suggested_from_the_code(api, tracker, monkeypatch):
    import base64
    readable = {"acme/api", "acme/tokens", "acme/demo"}
    files = {"package.json": '{"dependencies": {"tokens": "git+https://github.com/acme/tokens.git", "react": "github.com/facebook/react"}}'}

    class Hub:
        def __init__(self, repo, token):
            self.repo = repo

        def call(self, method, path, body=None, absolute=False):
            if path.startswith("/contents/"):
                name = path.removeprefix("/contents/")
                if name not in files:
                    raise RuntimeError("404")
                return {"content": base64.b64encode(files[name].encode()).decode()}, {}
            if self.repo not in readable:
                raise factory_api.http.HttpError(404, "Not Found", "https://api.github.com")
            return {}, {}

        def pages(self, path, limit=1000, absolute=False):
            return [{"html_url": f"https://github.com/{n}", "full_name": n, "description": f"about {n}", "private": True}
                    for n in sorted(readable)]

    from desktop import factory_api
    monkeypatch.setattr(factory_api, "GitHub", Hub)
    monkeypatch.setattr(factory_api.secrets, "github_token", lambda project=None: "t")
    store.update_project("demo", repo_url="https://github.com/acme/demo")
    form = {"id": "demo", "repo_url": "https://github.com/acme/demo", "tracker_type": "github"}

    saved = api.factory_save_project({**form, "related_repos": [
        {"url": "acme/api", "note": "  The REST   API "}, {"url": "https://github.com/acme/api.git"}, {"url": "acme/demo"}]})
    assert saved["project"]["related_repos"] == [{"url": "https://github.com/acme/api", "note": "The REST API"}]
    with pytest.raises(ValueError, match="can't read acme/secret"):
        api.factory_save_project({**form, "related_repos": [{"url": "acme/secret"}]})
    # A form that doesn't mention the list (the connect form) leaves it alone.
    assert api.factory_save_project(form)["project"]["related_repos"] == [{"url": "https://github.com/acme/api", "note": "The REST API"}]

    found = api.factory_related_repos("demo")
    assert [c["name"] for c in found["candidates"]] == ["acme/api", "acme/tokens"]          # not the project's own repo
    assert [(s["name"], s["reason"]) for s in found["suggested"]] == [("acme/tokens", "referenced in package.json")]


def test_a_merged_pull_request_closes_its_issue_and_stays_out_of_the_backlog(api, tracker, monkeypatch):
    monkeypatch.setattr(FactoryApi, "_factory_backlogs", {})
    tracker.list_backlog = lambda label, limit=100: [i for i in tracker.issues.values() if i.open and label not in i.labels]
    project = store.get_project("demo")

    def in_review(pr):
        task = api.factory_create_issue("demo", f"Task for PR {pr}")["item_id"]
        store.update_unlocked("demo", task, (store.READY,), status=store.IN_REVIEW, branch=f"factory/{pr}", pr_number=pr)
        store.link_pr("demo", pr, task)
        return task

    # GitHub didn't close the issue itself (other repo, or a non-default base branch): the factory does.
    one = in_review(11)
    sync.process_event(project, {"kind": "pr_closed", "pr_number": 11, "merged": True})
    item = store.get_item("demo", one)
    assert item["status"] == store.DONE and item["merged"] and item["issue_closed"]
    assert not tracker.issues[one].open and (one, "completed") in tracker.closed
    assert any(i == one and "pull request #11 was merged" in text for i, text in tracker.comments)

    # Already closed by GitHub: nothing more is written to the issue.
    two = in_review(12)
    tracker.issues[two].open = False
    sync.process_event(project, {"kind": "pr_closed", "pr_number": 12, "merged": True})
    assert store.get_item("demo", two)["issue_closed"] and (two, "completed") not in tracker.closed

    # The close fails (say the token can't write to the issues repo): the issue is open,
    # but the board still doesn't offer finished work as backlog.
    three = in_review(13)
    monkeypatch.setattr(tracker, "close_issue", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("403")))
    sync.process_event(project, {"kind": "pr_closed", "pr_number": 13, "merged": True})
    tracker.remove_label(three, "factory")
    assert tracker.issues[three].open and store.get_item("demo", three)["status"] == store.DONE
    assert three not in [i["id"] for i in api.factory_backlog("demo", True)["issues"]]

    # Someone reopens a finished issue for more work: it is backlog again, and can be handed over.
    tracker.issues[one].open = True
    tracker.remove_label(one, "factory")
    assert one in [i["id"] for i in api.factory_backlog("demo", True)["issues"]]
    api.factory_hand_off("demo", one)
    again = store.get_item("demo", one)
    assert again["status"] == store.READY and "merged" not in again and "pr_number" not in again


class ReviewHub:
    """GitHub, as far as reviewing and merging one pull request goes."""
    merged, mergeable, fail = [], True, None

    def __init__(self, repo="", token=""):
        pass

    def call(self, method, path, body=None, absolute=False):
        if ReviewHub.fail:
            raise ReviewHub.fail
        if method == "PUT" and path == "/pulls/7/merge":
            ReviewHub.merged.append(body)
            return {"merged": True}, {}
        if path == "/pulls/7":
            return {"head": {"sha": "abc"}, "base": {"ref": "main"}, "mergeable": ReviewHub.mergeable,
                    "mergeable_state": "clean", "state": "open", "changed_files": 2}, {}
        if path.startswith("/compare/main...factory%2F2"):
            return {"files": [{"filename": "b.py", "status": "modified", "patch": "@@ -1 +1 @@\n-x\n+y"}], "commits": [{"sha": "def"}]}, {}
        if path.startswith("/commits/abc/check-runs"):
            return {"check_runs": [{"name": "ci", "status": "completed", "conclusion": "success", "html_url": "https://ci"}]}, {}
        if path.startswith("/commits/"):
            return {"check_runs": [], "statuses": [{"context": "lint", "state": "pending", "target_url": ""}]}, {}
        raise AssertionError(path)

    def pages(self, path, limit=1000, absolute=False):
        return [{"filename": "a.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+print(1)"},
                {"filename": "logo.png", "status": "modified"}]


def test_review_and_merge_happen_in_the_app(api, tracker, monkeypatch):
    from factory import http
    monkeypatch.setattr(sync, "code_host", lambda project: ReviewHub())
    monkeypatch.setattr(ReviewHub, "merged", [])
    monkeypatch.setattr(ReviewHub, "fail", None)
    one = api.factory_create_issue("demo", "Add a thing")["item_id"]
    store.update_unlocked("demo", one, (store.READY,), status=store.IN_REVIEW, branch="factory/1", pr_number=7, pr_url="https://gh/7")
    store.link_pr("demo", 7, one)
    two = api.factory_create_issue("demo", "Gated thing")["item_id"]
    store.update_unlocked("demo", two, (store.READY,), status=store.IN_REVIEW, branch="factory/2",
                          pending_pr={"title": "t", "body": "b", "base": "main"})

    review = api.factory_review("demo", one)
    assert review["source"] == "pull request" and review["mergeable"] is True and review["head_sha"] == "abc"
    assert "diff --git a/a.py b/a.py\nnew file mode 100644\n@@ -0,0 +1 @@\n+print(1)" in review["diff"]
    assert "Binary files a/logo.png and b/logo.png differ" in review["diff"]
    assert review["checks"] == [{"name": "ci", "state": "success", "url": "https://ci"}, {"name": "lint", "state": "pending", "url": ""}]
    gated = api.factory_review("demo", two)                      # no pull request yet: the branch against the base
    assert gated["source"] == "branch" and "+y" in gated["diff"] and gated["pr_number"] is None

    # The inbox lists both, and says what each needs.
    needs = {n["item_id"]: n for n in api.factory_overview()["needs"]}
    assert needs[one]["kind"] == "review" and "merge pull request #7" in needs[one]["text"]
    assert needs[two]["kind"] == "approve"

    with pytest.raises(RuntimeError, match="open pull request"):
        api.factory_merge("demo", two)
    monkeypatch.setattr(ReviewHub, "fail", http.HttpError(405, '{"message": "Required status check is failing"}', "u"))
    with pytest.raises(RuntimeError, match="won't merge it yet \\(Required status check is failing\\)"):
        api.factory_merge("demo", one)
    assert store.get_item("demo", one)["status"] == store.IN_REVIEW
    monkeypatch.setattr(ReviewHub, "fail", None)
    assert api.factory_merge("demo", one) == {"merged": True, "pr_number": 7}
    assert ReviewHub.merged == [{"merge_method": "squash"}]
    done = store.get_item("demo", one)
    assert done["status"] == store.DONE and done["merged"] and (one, "completed") in tracker.closed
    assert one not in {n["item_id"] for n in api.factory_overview()["needs"]}


def test_an_items_work_is_reviewed_against_the_branch_it_targets(api, tracker, monkeypatch):
    asked = []

    class Hub(ReviewHub):
        def call(self, method, path, body=None, absolute=False):
            asked.append(path)
            if path == "/compare/try-x...factory%2F1":
                return {"files": [{"filename": "c.py", "status": "modified", "patch": "@@ -1 +1 @@\n-old\n+tried"}], "commits": [{"sha": "def"}]}, {}
            if path == "/pulls/8":                                # a pull request that doesn't say what it merges into
                return {"head": {"sha": "abc"}, "mergeable": True, "state": "open", "changed_files": 2}, {}
            return super().call(method, path, body, absolute)

    monkeypatch.setattr(sync, "code_host", lambda project: Hub())
    monkeypatch.setattr(ReviewHub, "fail", None)

    def in_review(title, **fields):
        item_id = api.factory_create_issue("demo", title)["item_id"]
        store.update_unlocked("demo", item_id, (store.READY,), status=store.IN_REVIEW, **fields)
        return item_id

    # Waiting for approval, no pull request yet: its branch against the branch it targets, not the project's.
    targeted = in_review("Try the new parser", branch="factory/1", target_branch="try-x",
                         pending_pr={"title": "t", "body": "b", "base": "try-x"})
    review = api.factory_review("demo", targeted)
    assert "/compare/try-x...factory%2F1" in asked and not [p for p in asked if p.startswith("/compare/main...")]
    assert (review["base"], review["source"], review["error"]) == ("try-x", "branch", "") and "+tried" in review["diff"]

    # An item without a target is compared with the project's base branch, as before.
    plain = in_review("Gated thing", branch="factory/2", pending_pr={"title": "t", "body": "b", "base": "main"})
    review = api.factory_review("demo", plain)
    assert [p for p in asked if p.startswith("/compare/")][-1] == "/compare/main...factory%2F2"
    assert (review["base"], review["source"]) == ("main", "branch")

    # A pull request says what it merges into itself, whatever the item targets ...
    with_pr = in_review("Add a thing", branch="factory/3", target_branch="try-x", pr_number=7)
    review = api.factory_review("demo", with_pr)
    assert (review["base"], review["source"]) == ("main", "pull request")
    # ... and when it doesn't, the item's target is what is shown.
    silent = in_review("Add another", branch="factory/4", target_branch="try-x", pr_number=8)
    assert api.factory_review("demo", silent)["base"] == "try-x"
    assert api.factory_review("demo", in_review("One more", branch="factory/5", pr_number=8))["base"] == "main"


def test_telling_the_agent_is_a_note_while_it_works_and_a_rework_afterwards(api, tracker):
    one = api.factory_create_issue("demo", "Add a thing")["item_id"]
    assert api.factory_tell_agent("demo", one, "Use the date helper.") == {"how": "note", "remembered": False}
    claimed = store.claim_item("demo", one, "s1")
    api.factory_tell_agent("demo", one, "And keep it small.", True)
    notes = [e for e in store.list_events("demo", one) if e["kind"] == "steer"]
    assert sorted(e["data"]["text"] for e in notes) == ["And keep it small.", "Use the date helper."]
    assert store.get_project("demo")["instructions"] == "- And keep it small."
    assert store.get_item("demo", one)["status"] == store.CLAIMED            # the agent keeps the item

    store.update_locked("demo", one, "s1", claimed["fence"], status=store.IN_REVIEW, release=True, branch="b", pr_number=3)
    assert api.factory_tell_agent("demo", one, "Handle the empty case.", True)["how"] == "rework"
    item = store.get_item("demo", one)
    assert item["status"] == store.READY and item["rework"]["feedback"] == "Handle the empty case."
    assert store.get_project("demo")["instructions"] == "- And keep it small.\n- Handle the empty case."
    store.update_unlocked("demo", one, (store.READY,), status=store.DONE)
    with pytest.raises(RuntimeError, match="finished"):
        api.factory_tell_agent("demo", one, "More.")
    with pytest.raises(ValueError):
        api.factory_tell_agent("demo", one, "  ")


def test_instructions_prices_and_a_monthly_budget_are_saved_and_enforced(api, tracker):
    from factory import dispatch
    form = {"id": "demo", "repo_url": "https://github.com/acme/demo", "tracker_type": "github"}
    with pytest.raises(ValueError, match="dollars per million"):
        api.factory_save_project({**form, "price_in": "cheap"})
    saved = api.factory_save_project({**form, "instructions": "Use pnpm.\n", "price_in": "3", "price_out": "15",
                                      "monthly_token_budget": "1000"})["project"]
    assert (saved["instructions"], saved["price_in"], saved["price_out"], saved["monthly_token_budget"]) == ("Use pnpm.", 3.0, 15.0, 1000)
    api.factory_create_issue("demo", "One")
    started = []
    start = lambda session, payload: started.append(payload["item"]["item_id"])  # noqa: E731

    store.add_usage("demo", 600, 300)
    assert api.factory_board("demo")["project"]["over_budget"] is False
    assert dispatch.dispatch({"demo": store.get_project("demo")}, start=start) == 1
    api.factory_create_issue("demo", "Two")
    store.add_usage("demo", 100, 50)
    view = api.factory_board("demo")["project"]
    assert view["usage"]["input_tokens"] == 700 and view["usage"]["runs"] == 2 and view["over_budget"] is True
    assert dispatch.dispatch({"demo": store.get_project("demo")}, start=start) == 0 and len(started) == 1
    store.update_project("demo", monthly_token_budget=0)                      # no cap: work flows again
    assert dispatch.dispatch({"demo": store.get_project("demo")}, start=start) == 1


def test_a_monthly_budget_can_be_set_to_no_limit_and_back(api, tracker):
    from factory import dispatch
    form = {"id": "demo", "repo_url": "https://github.com/acme/demo", "tracker_type": "github"}
    assert api.factory_overview()["defaults"]["monthly_token_budget"] is None      # a new project starts with no limit
    assert api.factory_save_project(form)["project"]["monthly_token_budget"] is None
    assert api.factory_save_project({**form, "monthly_token_budget": "1000"})["project"]["monthly_token_budget"] == 1000
    assert api.factory_save_project(form)["project"]["monthly_token_budget"] == 1000   # not in the form: left as it was
    with pytest.raises(ValueError, match="between 1 and .* empty for no limit"):   # zero is not a way to say "no limit"
        api.factory_save_project({**form, "monthly_token_budget": "0"})
    with pytest.raises(ValueError, match="must be a number"):
        api.factory_save_project({**form, "monthly_token_budget": "unlimited"})
    assert store.get_project("demo")["monthly_token_budget"] == 1000               # a refused form changes nothing

    api.factory_create_issue("demo", "One")
    store.add_usage("demo", 5_000_000, 1_000_000)
    started = []
    start = lambda session, payload: started.append(payload["item"]["item_id"])  # noqa: E731
    assert api.factory_board("demo")["project"]["over_budget"] is True
    assert dispatch.dispatch({"demo": store.get_project("demo")}, start=start) == 0

    for no_limit in (None, ""):                                                    # what the form sends for "No limit"
        api.factory_save_project({**form, "monthly_token_budget": "1000"})
        saved = api.factory_save_project({**form, "monthly_token_budget": no_limit})["project"]
        assert saved["monthly_token_budget"] is None
        assert "monthly_token_budget" not in store.get_project("demo")             # saved as no value, and read back that way
    view = api.factory_board("demo")["project"]
    assert view["monthly_token_budget"] is None and view["over_budget"] is False
    assert view["usage"]["input_tokens"] == 5_000_000 and view["usage"]["output_tokens"] == 1_000_000   # still counted
    overview = next(p for p in api.factory_overview()["projects"] if p["id"] == "demo")
    assert overview["monthly_token_budget"] is None and overview["over_budget"] is False
    assert dispatch.dispatch({"demo": store.get_project("demo")}, start=start) == 1 and len(started) == 1

    store.update_project("demo", monthly_token_budget=0)          # how "no cap" was stored before: reads as no limit
    view = api.factory_board("demo")["project"]
    assert view["monthly_token_budget"] is None and view["over_budget"] is False
    assert api.factory_save_project({**form, "monthly_token_budget": 2000})["project"]["monthly_token_budget"] == 2000
    assert api.factory_board("demo")["project"]["over_budget"] is True


def test_merge_all_queues_every_open_pull_request_and_can_be_stopped(api, tracker, monkeypatch):
    calls = []
    monkeypatch.setattr(sync, "merge_queue", lambda project: calls.append(project["id"]) or {"merged": [], "fixing": [], "waiting": [], "stopped": []})
    ids = []
    for n, pr in ((1, 7), (2, 8), (3, None)):
        tracker.add(n)
        sync.sync_project(store.get_project("demo"))
        claimed = store.claim_item("demo", str(n), f"s{n}")
        store.update_locked("demo", str(n), f"s{n}", claimed["fence"], status=store.IN_REVIEW, release=True,
                            branch=f"b{n}", **({"pr_number": pr} if pr else {"pending_pr": {"title": "t", "body": "b"}}))
        ids.append(str(n))
    with pytest.raises(ValueError):
        api.factory_merge_all("demo", "fast-forward")
    assert api.factory_merge_all("demo", "rebase")["queued"] == 2 and calls == ["demo"]
    views = {i["item_id"]: i for i in api.factory_board("demo")["items"]}
    assert [views[i]["automerge"] for i in ids] == [True, True, False]       # no pull request yet: not queued
    assert store.get_item("demo", "1")["automerge"] == "rebase"
    assert api.factory_merge_all("demo")["queued"] == 0                      # already queued
    assert api.factory_stop_merge_all("demo") == 2
    assert "automerge" not in store.get_item("demo", "1")


def test_projects_can_be_connected_through_more_than_one_github_account(api, tracker, monkeypatch):
    import boto3

    from agent import secrets as agent_secrets
    from desktop import factory_api, setup_api
    from factory import secrets

    monkeypatch.setenv("GITHUB_TOKEN_SECRET_ID", "cloudagent/github-token")
    monkeypatch.setattr(setup_api.SetupApi, "_account_cache", {})
    monkeypatch.setattr(setup_api.SetupApi, "_just_added", {})
    logins = {"default_token_0123456789": "dana", "second_token_0123456789": "dana-work", "newer_token_0123456789": "dana"}
    monkeypatch.setattr(setup_api.SetupApi, "_github_account",
                        staticmethod(lambda token: {"login": logins[token], "kind": "fine-grained", "scopes": []}))

    class Hub:
        def __init__(self, repo, token):
            self.token = token

        def call(self, method, url, body=None, absolute=False):
            return {"login": logins[self.token]}, {}

        def pages(self, *a, **k):
            return []

    monkeypatch.setattr(factory_api, "GitHub", Hub)
    client = boto3.client("secretsmanager", region_name="us-west-2")
    stored = lambda name: client.get_secret_value(SecretId=name)["SecretString"]  # noqa: E731
    listed = lambda: [(a["login"], a["default"], a["projects"]) for a in api.factory_github_accounts()["accounts"]]  # noqa: E731
    # A deployment from before accounts had names: only the default secret exists.
    client.create_secret(Name="cloudagent/github-token", SecretString="default_token_0123456789")
    secrets.get.cache_clear()

    accounts = api.factory_github_accounts()
    assert accounts["default"] == "dana" and listed() == [("dana", True, 1)]       # the demo project uses the default
    assert accounts["accounts"][0]["valid"] and "token" not in str(accounts)
    added = api.factory_add_github_account(" second_token_0123456789 ")
    assert added["login"] == "dana-work" and added["default"] is False
    assert stored("cloudagent/github-token/dana-work") == "second_token_0123456789"
    assert listed() == [("dana", True, 1), ("dana-work", False, 0)]
    assert api.factory_github_owners("dana-work")["user"] == "dana-work" and api.factory_github_owners()["user"] == "dana"
    assert api.factory_github_owners("dana")["user"] == "dana"                     # the default has no secret of its own yet

    # Adding the default account again replaces its token, in its own secret and the default one.
    assert api.factory_add_github_account("newer_token_0123456789")["default"] is True
    assert stored("cloudagent/github-token") == stored("cloudagent/github-token/dana") == "newer_token_0123456789"

    # A project picks its account; everything the factory does for it then uses that token.
    form = {"id": "work", "repo_url": "https://github.com/dana-work/app", "new": True}
    with pytest.raises(ValueError, match="isn't connected"):
        api.factory_save_project({**form, "github_account": "stranger"})
    saved = api.factory_save_project({**form, "github_account": "dana-work"})["project"]
    assert saved["github_account"] == "dana-work"
    project = store.get_project("work")
    assert project["github_secret_id"] == "cloudagent/github-token/dana-work"
    assert secrets.github_token(project) == "second_token_0123456789" and secrets.github_token(store.get_project("demo")) == "newer_token_0123456789"
    assert listed() == [("dana", True, 1), ("dana-work", False, 1)]
    # ...and so does the agent's sandbox, which the run points at the project's secret.
    agent_secrets.use_secret(project["github_secret_id"])
    assert agent_secrets.get_github_token() == "second_token_0123456789"
    agent_secrets.use_secret(None)
    assert agent_secrets.get_github_token() == "newer_token_0123456789"

    # Saving without the field keeps the account; choosing the default one clears it.
    api.factory_save_project({"id": "work", "repo_url": "https://github.com/dana-work/app"})
    assert store.get_project("work")["github_secret_id"] == "cloudagent/github-token/dana-work"
    with pytest.raises(RuntimeError, match="still used by work"):
        api.factory_remove_github_account("dana-work")
    with pytest.raises(ValueError, match="is the default"):
        api.factory_remove_github_account("dana")
    api.factory_save_project({"id": "work", "repo_url": "https://github.com/dana-work/app", "github_account": "dana"})
    assert "github_secret_id" not in store.get_project("work")

    # A new default is for new projects: the ones on the old default stay on it.
    with pytest.raises(ValueError, match="isn't connected"):
        api.factory_default_github_account("stranger")
    api.factory_default_github_account("dana-work")
    assert stored("cloudagent/github-token") == "second_token_0123456789"
    assert listed() == [("dana-work", True, 0), ("dana", False, 2)]
    assert {store.get_project(p)["github_secret_id"] for p in ("demo", "work")} == {"cloudagent/github-token/dana"}
    secrets.get.cache_clear()
    assert secrets.github_token(store.get_project("demo")) == "newer_token_0123456789"
    assert secrets.github_token() == "second_token_0123456789"
    fresh = api.factory_save_project({"id": "fresh", "repo_url": "https://github.com/dana-work/fresh", "new": True, "github_account": ""})
    assert fresh["project"]["github_account"] == "" and "github_secret_id" not in store.get_project("fresh")

    for name in ("demo", "work"):
        api.factory_save_project({"id": name, "repo_url": store.get_project(name)["repo_url"], "github_account": "dana-work"})
    api.factory_remove_github_account("dana")
    assert listed() == [("dana-work", True, 3)]


def test_the_default_model_is_saved_in_the_factory_and_read_by_each_run(api, monkeypatch):
    from agent import factory_run
    from desktop import setup_api

    monkeypatch.setenv("BEDROCK_MODEL_ID", "us.anthropic.claude-sonnet-5")
    checked = []

    def require(region, model_id):
        checked.append(model_id)
        if "broken" in model_id:
            raise RuntimeError(f"Bedrock wouldn't run {model_id}")
    monkeypatch.setattr(setup_api.SetupApi, "_require_model", staticmethod(require))
    run_model = lambda project: factory_run.Run({"project": project, "item": {"item_id": "1"}, "lock": {"owner": "o", "fence": 1}}).model_id  # noqa: E731

    # A deployment from before the setting existed: runs use the model it was deployed with, and it can't be changed here.
    assert api.factory_default_model()["live"] is False and store.default_model() == "us.anthropic.claude-sonnet-5"
    with pytest.raises(RuntimeError, match="Update the deployment"):
        api.factory_set_default_model("us.anthropic.claude-opus-5-5")

    store.set_default_model("us.anthropic.claude-sonnet-5")       # what a deploy from this version does
    assert api.factory_default_model() == {"model_id": "us.anthropic.claude-sonnet-5", "live": True}
    with pytest.raises(RuntimeError, match="wouldn't run"):
        api.factory_set_default_model("us.broken-model")
    assert api.factory_set_default_model(" us.anthropic.claude-opus-5-5 ")["model_id"] == "us.anthropic.claude-opus-5-5"
    assert checked == ["us.broken-model", "us.anthropic.claude-opus-5-5"]

    # The next run uses it, with no redeploy; a project's own model still wins.
    assert run_model({"id": "demo"}) == "us.anthropic.claude-opus-5-5"
    assert run_model({"id": "demo", "model_id": "us.anthropic.claude-haiku-5-5"}) == "us.anthropic.claude-haiku-5-5"
    assert store.get_settings().get("paused") in (None, False)   # the pause switch shares the record and is untouched


def test_a_default_model_that_takes_no_tool_definitions_is_not_saved(api, monkeypatch):
    import boto3
    from botocore.exceptions import ClientError

    from desktop import setup_api

    class Bedrock:
        requests = []

        def converse(self, **request):
            self.requests.append(request)
            if "toolConfig" in request and "text-only" in request["modelId"]:
                raise ClientError({"Error": {"Code": "ValidationException", "Message": "This model doesn't support tool use."}}, "Converse")

    real = boto3.client
    monkeypatch.setattr(setup_api.boto3, "client", lambda service, **kw: Bedrock() if service == "bedrock-runtime" else real(service, **kw))
    store.set_default_model("us.anthropic.claude-sonnet-5")

    with pytest.raises(RuntimeError, match="doesn't accept tool definitions") as refused:
        api.factory_set_default_model("acme.text-only-v1:0")
    assert "Enable access" not in str(refused.value)
    assert api.factory_default_model() == {"model_id": "us.anthropic.claude-sonnet-5", "live": True}     # the one before stays

    assert api.factory_set_default_model("openai.gpt-oss-120b-1:0")["model_id"] == "openai.gpt-oss-120b-1:0"
    assert ["toolConfig" in r for r in Bedrock.requests] == [False, True, False, True]


def test_projects_are_listed_in_the_order_they_were_connected(api, monkeypatch):
    real = store._iso
    for name, stamp in (("zebra", "2031-03-01T00:00:00Z"), ("apple", "2031-04-01T00:00:00Z")):     # connected in this order
        monkeypatch.setattr(store, "_iso", lambda ts=None, stamp=stamp: stamp)
        api.factory_save_project({"id": name, "repo_url": f"https://github.com/acme/{name}", "new": True, "webhook": False})
        monkeypatch.setattr(store, "_iso", real)
    api.factory_save_project({"id": "zebra", "repo_url": "https://github.com/acme/zebra", "trigger_label": "go"})   # an edit doesn't move it
    assert store.get_project("zebra")["created_at"] == "2031-03-01T00:00:00Z"
    assert [p["id"] for p in api.factory_overview()["projects"]] == ["apple", "zebra", "demo"]      # newest first


def test_an_items_live_view_carries_step_times_and_spend(api, monkeypatch):
    import time as clock

    import boto3

    from factory import config

    monkeypatch.setattr(config, "BUCKET_NAME", "runs-bucket")
    s3 = boto3.client("s3", region_name=config.REGION)
    s3.create_bucket(Bucket="runs-bucket", **({} if config.REGION == "us-east-1" else {"CreateBucketConfiguration": {"LocationConstraint": config.REGION}}))
    store.upsert_item("demo", "5", {"title": "Add a health check", "kind": "task"})
    claimed = store.claim_item("demo", "5", "agent-1")
    assert api.factory_live("demo", "5") == {"steps": [], "at": None}             # the sandbox hasn't reported yet

    now = clock.time()
    live = {"at": now, "active_at": now - 2, "tokens": 1_200_000, "budget": 4_000_000, "calls": 7, "steps": [
        {"type": "tool", "name": "shell", "input": json.dumps({"command": "npm test"}), "at": now - 20},
        {"type": "result", "ok": True, "output": "12 passed", "at": now - 5}]}
    s3.put_object(Bucket="runs-bucket", Key=f"runs/demo/5/attempt-{claimed['fence']}/live.json", Body=json.dumps(live).encode())
    detail = api.factory_live("demo", "5")
    assert detail["steps"][0]["at"] == now - 20 and detail["at"] == now and detail["active_at"] == now - 2
    assert (detail["tokens"], detail["budget"], detail["calls"]) == (1_200_000, 4_000_000, 7)
    assert all("live" not in i for i in api.factory_board("demo")["items"])       # the board's cards stay as they were


def test_a_queued_item_and_a_working_one_can_both_be_stopped(api, tracker, monkeypatch):
    import boto3

    from factory import dispatch

    stopped_sessions = []

    class Runtime:
        def stop_runtime_session(self, **kwargs):
            stopped_sessions.append(kwargs)

    real = boto3.client
    monkeypatch.setattr(boto3, "client", lambda name, **kw: Runtime() if name == "bedrock-agentcore" else real(name, **kw))
    arn = "arn:aws:bedrock-agentcore:us-west-2:1:runtime/cloudagent-x"
    monkeypatch.setenv("AGENT_RUNTIME_ARN", arn)

    started = []                                                                   # stands in for AgentCore, as dispatch calls it

    def start(session_id, payload):
        started.append(payload)

    def hand_to_an_agent():
        return dispatch.dispatch({p["id"]: p for p in store.list_projects()}, start=start)

    def busy():                                                                    # what the header's "Working" and "N/M agents" read
        return next(p for p in api.factory_overview()["projects"] if p["id"] == "demo")["busy"]

    queued = api.factory_create_issue("demo", "Queued work")["item_id"]
    assert api.factory_cancel("demo", queued) == {"was": "waiting", "sandbox_stopped": False}
    assert store.get_item("demo", queued)["status"] == store.CANCELLED and stopped_sessions == []

    # An agent is started on the item the way the factory starts one: it holds the lock and one of the project's agent slots.
    working = api.factory_create_issue("demo", "Work in progress")["item_id"]
    assert [i["item_id"] for i in store.query_status(store.READY)] == [working]    # the stopped one is not queued
    assert hand_to_an_agent() == 1 and [p["item"]["item_id"] for p in started] == [working]
    claimed = store.get_item("demo", working)
    session, owner, fence = claimed["session_id"], claimed["lock_owner"], claimed["fence"]
    assert claimed["status"] in store.ACTIVE and session and owner == started[0]["lock"]["owner"]
    assert store.busy_slots("demo") == 1 and busy() == 1

    assert api.factory_cancel("demo", working) == {"was": "working", "sandbox_stopped": True}
    assert store.busy_slots("demo") == 0                                           # the next queued item can start
    assert busy() == 0                                                             # and the header reads Idle, 0 agents
    item = store.get_item("demo", working)
    assert item["status"] == store.CANCELLED and "lock_owner" not in item
    assert stopped_sessions == [{"agentRuntimeArn": arn, "runtimeSessionId": session, "qualifier": "DEFAULT"}]
    assert "factory" not in tracker.issues[working].labels and tracker.issues[working].open   # back in the backlog
    # The agent can no longer write to the item, which is how it learns to stop without publishing.
    assert not store.renew_lock("demo", working, owner, fence)
    assert not store.update_locked("demo", working, owner, fence, status=store.IN_REVIEW)
    assert store.get_item("demo", working)["status"] == store.CANCELLED
    assert any(e["kind"] == "cancelled" for e in store.list_events("demo", working))

    api.factory_retry("demo", working)                                             # and it can be started again
    assert store.get_item("demo", working)["status"] == store.READY
    # Handed over again, another agent takes it; stopping that one leaves no slot behind either.
    assert hand_to_an_agent() == 1 and [p["item"]["item_id"] for p in started] == [working, working]
    again = store.get_item("demo", working)
    assert again["session_id"] != session and again["fence"] > fence
    assert store.busy_slots("demo") == 1 and busy() == 1
    assert api.factory_cancel("demo", working) == {"was": "working", "sandbox_stopped": True}
    assert stopped_sessions[1:] == [{"agentRuntimeArn": arn, "runtimeSessionId": again["session_id"], "qualifier": "DEFAULT"}]
    assert store.busy_slots("demo") == 0 and busy() == 0
    assert store.get_item("demo", working)["status"] == store.CANCELLED

    store.update_unlocked("demo", working, (store.CANCELLED,), status=store.DONE)
    with pytest.raises(RuntimeError, match="already finished"):
        api.factory_cancel("demo", working)


def test_an_items_checks_are_shown_with_their_output_and_what_was_already_failing(api, monkeypatch):
    import boto3

    from factory import config

    monkeypatch.setattr(config, "BUCKET_NAME", "runs-bucket")
    s3 = boto3.client("s3", region_name=config.REGION)
    s3.create_bucket(Bucket="runs-bucket", **({} if config.REGION == "us-east-1" else {"CreateBucketConfiguration": {"LocationConstraint": config.REGION}}))
    store.upsert_item("demo", "5", {"title": "Add a health check", "kind": "task"})
    assert api.factory_checks("demo", "5") == {"checks": [], "at": None, "message": ""}

    def check(name, code, seconds=1.0, **more):
        return {"name": name, "command": f"make {name}", "exit_code": code, "seconds": seconds, "timed_out": False, "passed": code == 0, **more}

    # A run from before checks were marked: the baseline says which were failing anyway.
    store.add_event("demo", "5", "baseline", "3 checks (detected); already failing: test", checks=[check("compile", 0), check("test", 1, 0), check("lint", 127)])
    store.add_event("demo", "5", "checks", "all checks passed", checks=[check("compile", 0), check("test", 1, 12.8), check("lint", 127)], round=0)
    for attempt, tail in (("9", "9 failed, 46 errors"), ("10", "2 failed, 87 passed")):   # the newest attempt, not the last by name
        s3.put_object(Bucket="runs-bucket", Key=f"runs/demo/5/attempt-{attempt}/checks.json",
                      Body=json.dumps([{**check("compile", 0), "stdout": "", "stderr": ""}, {**check("test", 1), "stdout": tail, "stderr": "boom"}]).encode())
    seen = api.factory_checks("demo", "5")
    states = {c["name"]: c["state"] for c in seen["checks"]}
    assert states == {"compile": "passed", "test": "already_failing", "lint": "not_installed"} and seen["message"] == "all checks passed"
    test = seen["checks"][1]
    assert (test["stdout"], test["stderr"], test["has_output"], test["seconds"]) == ("2 failed, 87 passed", "boom", True, 12.8)
    assert test["before"] == {"exit_code": 1, "seconds": 0.0, "has_output": False, "stdout": "", "stderr": ""}   # that run's output wasn't kept then
    assert seen["checks"][2]["has_output"] is False

    # A newer run marks them itself and keeps the output from before the change, and a real failure is a failure.
    import time as clock
    clock.sleep(1.1)   # events are ordered to the second
    store.add_event("demo", "5", "baseline", "2 checks", checks=[check("compile", 0), check("test", 1)])
    store.add_event("demo", "5", "checks", "failing: compile", round=1,
                    checks=[check("compile", 1, already_failing=False), check("test", 1, already_failing=True)])
    s3.put_object(Bucket="runs-bucket", Key="runs/demo/5/attempt-11/checks-before.json",
                  Body=json.dumps([{**check("test", 1), "stdout": "", "stderr": "No module named pytest"}]).encode())
    seen = api.factory_checks("demo", "5")
    assert [c["state"] for c in seen["checks"]] == ["failed", "already_failing"]
    assert seen["checks"][1]["before"]["stderr"] == "No module named pytest" and seen["checks"][0]["before"] is None


def test_a_stopped_issue_whose_label_will_not_come_off_is_still_in_the_backlog(api, tracker, monkeypatch):
    from factory import sync
    tracker.list_backlog = lambda label, limit=100: [i for i in tracker.issues.values() if i.open and label not in i.labels]
    monkeypatch.setattr(FactoryApi, "_factory_backlogs", {})
    stopped = api.factory_create_issue("demo", "Stop me")["item_id"]
    remove, broken = tracker.remove_label, [True]

    def remove_label(issue_id, label):
        if broken[0]:
            raise RuntimeError("403 Resource not accessible")
        remove(issue_id, label)

    monkeypatch.setattr(tracker, "remove_label", remove_label)
    assert api.factory_cancel("demo", stopped)["was"] == "waiting"
    assert "factory" in tracker.issues[stopped].labels               # the tracker kept the label

    # It is on neither the board nor the tracker's list of unlabelled issues, so the backlog adds it, and says why.
    held = [i for i in api.factory_backlog("demo", refresh=True)["issues"] if i["id"] == stopped]
    assert len(held) == 1 and held[0]["unlabelling"] is True and held[0]["unlabel_error"] == "403 Resource not accessible"
    assert held[0]["title"] == "Stop me"

    # Once the label is off it is an ordinary backlog issue again, listed once.
    broken[0] = False
    sync.sync_project(store.get_project("demo"))
    listed = [i for i in api.factory_backlog("demo", refresh=True)["issues"] if i["id"] == stopped]
    assert len(listed) == 1 and "unlabelling" not in listed[0]

    # Handing a held issue over again queues it, with nothing left over from the stop.
    broken[0] = True
    again = api.factory_create_issue("demo", "Stop me too")["item_id"]
    api.factory_cancel("demo", again)
    api.factory_hand_off("demo", again)
    item = store.get_item("demo", again)
    assert item["status"] == store.READY and "unlabelling" not in item and "unlabel_error" not in item
    assert sync.sync_project(store.get_project("demo"))["requeued"] == 0 and store.get_item("demo", again)["status"] == store.READY


def test_a_closed_issue_does_not_come_back_as_backlog_while_the_tracker_catches_up(api, tracker, monkeypatch):
    """GitHub's list of open issues lags a close by a few seconds. The item is off the board by then,
    so the issue used to show up in Backlog for one refresh and then vanish."""
    lagging = {}                                   # what the tracker's list still says: every issue, open
    tracker.list_backlog = lambda label, limit=100: [i for i in lagging.values() if label not in i.labels]
    task = api.factory_create_issue("demo", "Not wanted after all")["item_id"]
    other = tracker.add(900, "Someday", labels=())
    lagging.update({task: tracker.issues[task], other.id: other})
    store.update_unlocked("demo", task, (store.READY,), status=store.FAILED)
    assert [i["id"] for i in api.factory_backlog("demo", True)["issues"]] == ["900"]       # the failed item is on the board

    api.factory_close_issue("demo", task)
    assert not tracker.issues[task].open and store.get_item("demo", task)["status"] == store.CANCELLED
    assert [i["id"] for i in api.factory_backlog("demo", True)["issues"]] == ["900"]       # the stale list is not believed
    assert [i["id"] for i in api.factory_backlog("demo")["issues"]] == ["900"]

    # Once the tracker has had time to catch up it is believed again: an issue reopened there is backlog.
    FactoryApi._factory_closed = {key: 0 for key in FactoryApi._factory_closed}                # once that time has passed
    assert [i["id"] for i in api.factory_backlog("demo", True)["issues"]] == [task, "900"]


def test_a_conflict_an_agent_already_resolved_is_not_still_shown(api, tracker, monkeypatch):
    """The flag is set by a sync and used to stay until the next one that got an answer from GitHub.
    A pull request an agent had already brought up to date said "merge conflict" for minutes."""
    state = {"mergeable": False, "calls": 0}

    class Host:
        def call(self, method, path):
            state["calls"] += 1
            if state["mergeable"] == "down":
                raise RuntimeError("GitHub didn't answer")
            return {"state": "open", "mergeable": state["mergeable"], "head": {"sha": "h2"}, "base": {"sha": "b2", "ref": "main"}}, {}

    monkeypatch.setattr(sync, "code_host", lambda p: Host())
    task = api.factory_create_issue("demo", "Attach screenshots")["item_id"]
    store.update_unlocked("demo", task, (store.READY,), status=store.IN_REVIEW, pr_number=23, conflicted=True, conflict_key="h1:b1")
    other = api.factory_create_issue("demo", "No conflict here")["item_id"]
    store.update_unlocked("demo", other, (store.READY,), status=store.IN_REVIEW, pr_number=24)

    def flagged():
        return next(i for i in api.factory_board("demo")["items"] if i["item_id"] == task)["conflicted"]

    assert flagged() and state["calls"] == 1                    # it really conflicts; only the flagged one is asked about
    assert flagged() and state["calls"] == 1                    # and not again on every refresh of the board
    FactoryApi._factory_conflict_checks.clear()
    state["mergeable"] = None                                   # GitHub is still working it out: no change
    assert flagged()
    FactoryApi._factory_conflict_checks.clear()
    state["mergeable"] = "down"
    assert flagged()
    FactoryApi._factory_conflict_checks.clear()
    state["mergeable"] = True                                   # the agent's rework has landed
    assert api.factory_item("demo", task)["conflicted"] is False and not flagged()
    assert "conflicted" not in store.get_item("demo", task)
    assert [e["message"] for e in store.list_events("demo", task) if e["kind"] == "conflict"] == ["the pull request merges cleanly again"]
    assert not any(n["kind"] == "conflict" for n in api.factory_overview()["needs"])
    calls = state["calls"]
    api.factory_board("demo")
    assert state["calls"] == calls                              # nothing is flagged any more, so GitHub isn't asked


def test_releasing_a_plan_reports_what_was_really_queued(api, tracker, monkeypatch):
    tracker.add(1, "PRD", labels=("factory", "prd"))
    sync.sync_project(store.get_project("demo"))
    for n in (10, 11):
        tracker.add(n, f"Sub-task {n}", labels=("factory:proposed",))
    store.update_unlocked("demo", "1", (store.READY,), status=store.PLANNED, plan_issues={"a": "10", "b": "11"})
    quiet = tracker.add_label
    monkeypatch.setattr(tracker, "add_label", lambda issue_id, label: None if str(issue_id) == "11" else quiet(issue_id, label))

    result = api.factory_approve("demo", "1")
    assert result["released"] == 1 and [f["id"] for f in result["failed"]] == ["11"] and "label" in result["failed"][0]["reason"]
    assert store.get_item("demo", "10")["status"] == store.READY
    with pytest.raises(RuntimeError, match="Nothing was released: #11"):            # no confetti for a release that didn't happen
        api.factory_approve("demo", "1", ["11"])


def test_an_issue_is_read_from_the_tracker_as_it_is_now(api, tracker):
    tracker.add(10, "Add the endpoint", "Serve **/things**.\n\n### Acceptance criteria\n- [ ] It answers", labels=("factory:proposed",))
    assert store.get_item("demo", "10") is None                                     # proposed: an issue, not yet an item here
    assert api.factory_issue("demo", "10") == {
        "title": "Add the endpoint", "body": "Serve **/things**.\n\n### Acceptance criteria\n- [ ] It answers",
        "url": "https://t/10", "labels": ["factory:proposed"], "open": True, "pull_request": False}

    tracker.issues["10"].body = "Edited in the tracker."                             # what the released agent would be given
    tracker.issues["10"].open = False
    assert api.factory_issue("demo", 10) == {"title": "Add the endpoint", "body": "Edited in the tracker.", "url": "https://t/10",
                                             "labels": ["factory:proposed"], "open": False, "pull_request": False}
    tracker.issues["10"].pull_request = True                                         # GitHub reads a pull request as an issue; it is said
    assert api.factory_issue("demo", "10")["pull_request"] is True
    assert store.list_items("demo") == [] and tracker.comments == [] and tracker.closed == []   # reading changes nothing


def test_reading_an_issue_the_tracker_does_not_have_or_cannot_give_says_so(api, tracker, monkeypatch):
    with pytest.raises(KeyError, match="no issue '404'"):
        api.factory_issue("demo", "404")
    with pytest.raises(KeyError, match="no project named 'nope'"):
        api.factory_issue("nope", "10")

    def down(issue_id):
        raise RuntimeError("GitHub answered 502")
    monkeypatch.setattr(tracker, "get_issue", down)
    with pytest.raises(RuntimeError, match="502"):                                  # the panel shows it, with a way to try again
        api.factory_issue("demo", "10")


def test_an_items_plan_carries_what_the_planner_wrote_for_each_task(api, tracker):
    tracker.add(1, "PRD", labels=("factory", "prd"))
    sync.sync_project(store.get_project("demo"))
    plan = [{"key": "a", "title": "Schema", "description": "Add the table.", "acceptance_criteria": ["It migrates"], "files": ["db/schema.sql"], "size": "S"},
            {"key": "b", "title": "API", "description": "Serve it.", "acceptance_criteria": ["It answers", "It is tested"], "depends_on": ["a"]}]
    store.update_unlocked("demo", "1", (store.READY,), status=store.PLANNED, plan=plan, plan_issues={"a": "10"})

    first, second = api.factory_item("demo", "1")["plan"]
    assert (first["issue_id"], first["description"], first["acceptance_criteria"], first["files"]) == ("10", "Add the table.", ["It migrates"], ["db/schema.sql"])
    assert (second["issue_id"], second["description"], second["acceptance_criteria"], second["files"]) == (None, "Serve it.", ["It answers", "It is tested"], [])
    assert second["depends_on"] == ["a"] and (first["size"], second["size"]) == ("S", "")


# The app's real page with the Python side stubbed: item 1 waits for an item of the factory's, an issue nobody handed
# over, one in another repository, and one whose state no sync has read yet. A fifth, closed, no longer holds it.
WAITING_BRIDGE = """
const dep = (id, title, status, url, open) => ({ item_id: id, title, status, url, open });
const deps = [dep("2", "Add users table", "IN_REVIEW", "https://t/2", null), dep("3", "Pick a session store", null, "https://t/3", true),
              dep("acme/other#12", "Ship the auth service", null, "https://elsewhere/12", true), dep("8", "", null, "", null),
              dep("acme/other#3", "Agree on the token format", null, "https://elsewhere/3", false)];
const item = (id, status, more = {}) => ({ item_id: id, title: `Item ${id}`, status, kind: "task", blocked_by: [], plan_issues: [], priority: 3,
                                           attempts: 0, created_at: NOW - 900, updated_at: NOW - 300, events: [], ...more });
const items = [item("1", "READY", { blocked_by: ["2", "3", "acme/other#12", "8"] }), item("2", "IN_REVIEW", { pr_number: 9 })];
const project = { id: "demo", repo_url: "https://github.com/acme/demo", tracker_type: "github", trigger_label: "agent", max_agents: 2,
                  busy: 0, paused: false, has_backlog: false, counts: { READY: 1, IN_REVIEW: 1, FAILED: 0 } };
window.opened = [];
const backend = {
  get_settings: async () => ({ arn: "arn:aws:bedrock-agentcore:us-east-1:1:runtime/demo", region: "us-east-1", ui: {} }),
  list_sessions: async () => [], recent_repos: async () => [],
  check_connection: async () => ({ account: "1", runtime: { status: "READY" } }),
  factory_overview: async () => ({ connected: true, paused: false, projects: [project], working: [], needs: [] }),
  factory_board: async () => ({ items, hidden_done: 0 }),
  factory_item: async (pid, id) => ({ ...items.find((i) => i.item_id === id), deps: deps.map((d) => d.item_id), deps_detail: id === "1" ? deps : [],
                                      plan_detail: [], plan: [], artifacts: [] }),
  factory_activity: async () => [],
  open_url: async (url) => { window.opened.push(url); },
};
window.pywebview = { api: new Proxy(backend, { get: (target, name) => target[name] || (async () => ({})) }) };
"""


def test_the_chip_and_the_panel_say_what_an_item_waits_for_in_words_true_of_an_issue_that_is_not_an_item(browser):
    ui = Path(__file__).parent.parent / "desktop" / "ui"
    source = (ui / "factory.js").read_text()
    assert "Starts when these merge" not in source and "to merge before an agent starts" not in source

    page = browser.new_page(viewport={"width": 1500, "height": 800})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(f"const NOW = {time.time()};{WAITING_BRIDGE}")
    page.goto((ui / "index.html").as_uri())
    chip = page.locator('.f-card[data-item="1"] .f-chip.warn')
    chip.wait_for()
    finished = "merged if the factory is working on them, closed otherwise"
    assert chip.inner_text() == "waiting on #2, #3, acme/other#12, #8"
    assert chip.get_attribute("title") == f"Starts when these are finished: {finished}"

    page.click('.f-card[data-item="1"]')
    note = page.locator("#f-drawer .dr-note.warn")
    note.wait_for()
    assert note.inner_text() == f"Waiting on #2, #3, acme/other#12, #8 to be finished before an agent starts: {finished}."

    rows = page.locator("#f-drawer .dr-links .dr-link")
    assert [" ".join(text.split()) for text in rows.all_inner_texts()] == [
        "#2 Add users table In review", "#3 Pick a session store open", "acme/other#12 Ship the auth service open",
        "#8 state unknown", "acme/other#3 Agree on the token format closed"]
    # An item of the factory's opens its own panel; an issue that isn't one opens in the tracker, when its address is known.
    assert rows.nth(0).get_attribute("data-goto") == "2" and rows.nth(0).get_attribute("data-href") is None
    assert [rows.nth(n).get_attribute("data-href") for n in (1, 2, 3, 4)] == ["https://t/3", "https://elsewhere/12", None, "https://elsewhere/3"]
    assert rows.nth(3).is_disabled() and not rows.nth(1).is_disabled()
    rows.nth(2).click()
    assert page.evaluate("window.opened") == ["https://elsewhere/12"] and errors == []
    page.close()
