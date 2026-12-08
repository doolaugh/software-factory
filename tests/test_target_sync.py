"""An issue's `base:<branch>` label becomes its item's target when the issue is synced, stays
as it is once work has started, and holds the item while it can't be followed."""

import pytest

from factory import dispatch, store, sync, target


class Sandboxes:
    """Stands in for AgentCore: records which sessions were started."""

    def __init__(self):
        self.started = []

    def __call__(self, session_id, payload):
        self.started.append(payload)


def _projects():
    return {p["id"]: p for p in store.list_projects()}


def _start():
    """One dispatch tick: the payloads of the items it started."""
    sandboxes = Sandboxes()
    dispatch.dispatch(_projects(), start=sandboxes)
    return sandboxes.started


def _relabel(tracker, issue_id, *labels):
    tracker.issues[str(issue_id)].labels[:] = ["factory", *labels]


def test_a_base_label_is_stored_as_the_target_of_a_synced_and_of_a_queued_issue(project, tracker):
    tracker.add(1, "synced", labels=["factory", "base:try-x"])
    queued = tracker.add(2, "queued", labels=["factory", "base:release/2.0"])
    sync.queue_issue(project, queued)
    assert sync.sync_project(project)["new"] == 1
    one, two = store.get_item("demo", "1"), store.get_item("demo", "2")
    assert one["target_branch"] == "try-x" and "target_error" not in one
    assert two["target_branch"] == "release/2.0" and "target_error" not in two
    assert target.of(project, one) == "try-x"


def test_an_issue_without_a_base_label_stores_what_it_did_before_and_the_projects_own_branch_is_no_target(project, tracker):
    tracker.add(1, "plain")
    tracker.add(2, "explicit", labels=["factory", "base:main"])
    sync.sync_project(project)
    sync.sync_project(project)                                    # a refresh adds nothing either
    one, two = store.get_item("demo", "1"), store.get_item("demo", "2")
    for item in (one, two):
        assert "target_branch" not in item and "target_error" not in item
    assert set(one) == set(two)                                   # no new keys, not even empty ones
    assert target.of(project, two) == "main"

    # The project's `base_branch` decides, not the name "main".
    store.update_project("demo", base_branch="develop")
    tracker.add(3, "on develop", labels=["factory", "base:develop"])
    tracker.add(4, "on main", labels=["factory", "base:main"])
    sync.sync_project(store.get_project("demo"))
    assert "target_branch" not in store.get_item("demo", "3")
    assert store.get_item("demo", "4")["target_branch"] == "main"
    assert store.get_item("demo", "2")["target_branch"] == "main"  # unstarted, so it follows the project's new base


@pytest.mark.parametrize("labels", [("base:one", "base:two"), ("base:bad name",)])
def test_an_issue_with_bad_base_labels_is_held_until_they_are_fixed(project, tracker, labels):
    tracker.add(1, "held", labels=["factory", *labels])
    tracker.add(2, "fine")
    sync.sync_project(project)
    held = store.get_item("demo", "1")
    assert held["status"] == store.READY and held["target_error"] and "target_branch" not in held
    assert held["target_error"] == target.read(labels)[1]

    assert [p["item"]["item_id"] for p in _start()] == ["2"]     # the held item is passed over, the next one starts
    after = store.get_item("demo", "1")
    assert (after["status"], after["attempts"]) == (store.READY, 0) and "lock_owner" not in after
    assert _start() == []                                         # nor does a later tick start it
    assert sync.sync_project(project)["new"] == 0
    assert store.get_item("demo", "1")["target_error"] == held["target_error"]

    _relabel(tracker, 1, "base:try-x")
    sync.sync_project(project)
    fixed = store.get_item("demo", "1")
    assert "target_error" not in fixed and fixed["target_branch"] == "try-x"
    started = _start()
    assert [p["item"]["item_id"] for p in started] == ["1"] and started[0]["item"]["target_branch"] == "try-x"
    assert store.get_item("demo", "1")["status"] == store.CLAIMED


def test_a_held_item_is_not_failed_for_its_labels_but_gives_up_after_its_attempts_like_any_other(project, tracker):
    tracker.add(1, "held", labels=["factory", "base:bad name"])
    sync.sync_project(project)
    for _ in range(3):
        assert _start() == []
    assert store.get_item("demo", "1")["status"] == store.READY

    store.update_unlocked("demo", "1", (store.READY,), attempts=99)   # the max_attempts check comes first
    assert _start() == [] and store.get_item("demo", "1")["status"] == store.FAILED


def test_the_target_of_an_unstarted_item_follows_its_labels(project, tracker):
    tracker.add(1, "moves", labels=["factory", "base:try-x"])
    sync.sync_project(project)

    _relabel(tracker, 1, "base:try-y")
    sync.sync_project(project)
    assert store.get_item("demo", "1")["target_branch"] == "try-y"

    _relabel(tracker, 1, "base:try-y", "base:try-z")              # a good label that turns bad: the target goes, the reason comes
    sync.sync_project(project)
    item = store.get_item("demo", "1")
    assert "target_branch" not in item and "two target labels" in item["target_error"]

    _relabel(tracker, 1)                                          # no label at all: neither is left
    sync.sync_project(project)
    item = store.get_item("demo", "1")
    assert "target_branch" not in item and "target_error" not in item and item["status"] == store.READY

    _relabel(tracker, 1, "base:try-x")
    sync.sync_project(project)
    _relabel(tracker, 1)
    sync.queue_issue(project, tracker.issues["1"])                # queueing it again reads the labels as a sync does
    assert "target_branch" not in store.get_item("demo", "1")

    # A failed or cancelled item no agent has started is still unstarted.
    _relabel(tracker, 1, "base:try-x")
    store.update_unlocked("demo", "1", (store.READY,), status=store.FAILED)
    sync.sync_project(project)
    assert store.get_item("demo", "1")["target_branch"] == "try-x"


def test_a_sync_that_changes_no_target_writes_nothing_to_the_item(project, tracker, monkeypatch):
    tracker.add(1, "plain")
    tracker.add(2, "targeted", labels=["factory", "base:try-x"])
    tracker.add(3, "held", labels=["factory", "base:bad name"])
    sync.sync_project(project)

    writes, update = [], store.update_unlocked
    monkeypatch.setattr(store, "update_unlocked", lambda *args, **kwargs: writes.append((args, kwargs)) or update(*args, **kwargs))
    sync.sync_project(project)
    assert writes == []
    _relabel(tracker, 2, "base:try-y")
    sync.sync_project(project)
    assert [(args[1], kwargs) for args, kwargs in writes] == [("2", {"removes": (), "target_branch": "try-y"})]


@pytest.mark.parametrize("started", ["branch", "pr_number", "pending_pr", "claimed", "running"])
@pytest.mark.parametrize("now", [("base:other",), (), ("base:bad name",), ("base:one", "base:two")])
def test_a_label_changed_after_work_started_does_not_move_the_work(project, tracker, started, now):
    tracker.add(1, "under way", labels=["factory", "base:try-x"])
    tracker.add(2, "under way on the base branch")
    sync.sync_project(project)
    for item_id in ("1", "2"):
        if started in ("claimed", "running"):
            claimed = store.claim_item("demo", item_id, "s" + item_id)
            if started == "running":
                store.update_locked("demo", item_id, "s" + item_id, claimed["fence"], status=store.RUNNING)
        else:
            value = {"branch": "factory/1", "pr_number": 7, "pending_pr": {"title": "t"}}[started]
            store.update_unlocked("demo", item_id, (store.READY,), **{started: value})

    _relabel(tracker, 1, *now)
    _relabel(tracker, 2, *(now or ("base:try-x",)))
    sync.sync_project(project)
    sync.queue_issue(project, tracker.issues["1"])
    one, two = store.get_item("demo", "1"), store.get_item("demo", "2")
    assert one["target_branch"] == "try-x" and "target_error" not in one
    assert "target_branch" not in two and "target_error" not in two
    assert one["labels"] == ["factory", *now]                     # the labels themselves are refreshed as before


def test_the_target_is_applied_when_the_dependency_links_cannot_be_read(project, tracker, monkeypatch):
    tracker.add(1, "first")
    tracker.add(2, "second", labels=["factory", "base:try-x"])
    tracker.block(2, by=1)
    sync.sync_project(project)

    def unreadable(issue):
        raise RuntimeError("tracker is down")

    monkeypatch.setattr(tracker, "blocked_by", unreadable)
    _relabel(tracker, 2, "base:try-y")
    _relabel(tracker, 1, "base:bad name")
    tracker.add(3, "new", labels=["factory", "base:try-z"])
    sync.sync_project(project)
    one, two = store.get_item("demo", "1"), store.get_item("demo", "2")
    assert two["target_branch"] == "try-y" and two["deps"] == ["1"]   # the stored dependencies stand
    assert one["target_error"] and "target_branch" not in one
    assert store.get_item("demo", "3") is None                    # still not queued without its links

    _relabel(tracker, 2)
    sync.sync_project(project)
    assert "target_branch" not in store.get_item("demo", "2")


def test_the_agent_is_handed_the_stored_target(project, tracker):
    tracker.add(1, "targeted", labels=["factory", "base:try-x"])
    tracker.add(2, "plain")
    sync.sync_project(project)
    payloads = {p["item"]["item_id"]: p for p in _start()}
    assert payloads["1"]["item"]["target_branch"] == "try-x"
    assert "target_branch" in payloads["2"]["item"] and payloads["2"]["item"]["target_branch"] is None

    item = {**store.get_item("demo", "1"), "target_branch": "release/2.0"}
    assert dispatch.agent_payload(project, item, 0)["item"]["target_branch"] == "release/2.0"
