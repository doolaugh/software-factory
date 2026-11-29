"""The one-time conversion of stored dependencies into tracker links (factory/convert.py).

This is the one test file that carries description lines such as 'Depends on #2': they are what
the stored dependencies came from, and the conversion must leave them where they are."""

import pytest

from factory import convert, dispatch, http, store, sync


def _seed(tracker, item_id, deps=(), status=store.READY, **issue):
    """An issue in the tracker and its item in the store, waiting for `deps` as a description line
    left it."""
    body = "".join(f"Depends on #{dep}\n" for dep in deps)
    tracker.add(item_id, f"Task {item_id}", body, **issue)
    store.upsert_item("demo", str(item_id), {"title": f"Task {item_id}", "body": body, "deps": [str(d) for d in deps]})
    if status != store.READY:
        assert store.update_unlocked("demo", str(item_id), (store.READY,), status=status)


def _writes(tracker):
    return [entry for entry in tracker.log if entry[0] == "link"]


def _events(item_id, kind):
    return [e for e in store.list_events("demo", str(item_id)) if e["kind"] == kind]


def _started():
    """Run the dispatcher once; the ids of the items it started an agent for."""
    started = []
    dispatch.dispatch({"demo": store.get_project("demo")}, start=lambda session_id, payload: started.append(payload["item"]["item_id"]))
    return sorted(started)


def test_a_stored_dependency_becomes_a_link_once_and_the_description_is_left_alone(project, tracker):
    _seed(tracker, 1, deps=[2])
    _seed(tracker, 2)

    assert convert.link_stored_deps(project, tracker) == {"linked": 1, "failed": 0, "cancelled": 0}
    assert tracker.links == {"1": ["2"]} and _writes(tracker) == [("link", "1", "2")]
    assert tracker.issues["1"].body == "Depends on #2\n" and store.get_item("demo", "1")["body"] == "Depends on #2\n"
    assert store.get_item("demo", "1")["status"] == store.READY and store.get_item("demo", "1")["deps"] == ["2"]
    assert store.get_project("demo")["deps_linked_at"]

    # A second run writes nothing, and reads nothing either: the marker is all it looks at.
    tracker.get_issue = tracker.add_dependency = lambda *a: pytest.fail("the conversion ran twice")
    assert convert.link_stored_deps(store.get_project("demo"), tracker) == {"linked": 0, "failed": 0, "cancelled": 0}
    assert _writes(tracker) == [("link", "1", "2")]

    # A person removes the link. The old line is still in the description, and the link stays removed,
    # also for a caller holding the project as it was before the conversion.
    tracker.unblock(1, by=2)
    assert "deps_linked_at" not in project
    for stale_or_not in (project, store.get_project("demo")):
        convert.link_stored_deps(stale_or_not, tracker)
    assert tracker.links == {"1": []} and _writes(tracker) == [("link", "1", "2")]


def test_only_dependencies_that_hold_something_today_and_are_not_linked_yet_are_written(project, tracker):
    _seed(tracker, 1, deps=[2, 3, 4, 5, 6, 77])    # 5 and 77 are not items: a closed issue, and one that doesn't exist
    _seed(tracker, 2)
    _seed(tracker, 3, status=store.DONE)
    _seed(tracker, 4, status=store.FAILED)
    tracker.add(5, "Closed by hand", labels=(), open=False)
    tracker.add_outside(6)                          # not an item either, but open: the dispatcher waits for it
    _seed(tracker, 7, deps=[2], status=store.DONE)  # finished itself: nothing to keep waiting
    _seed(tracker, 8, deps=[2], status=store.IN_REVIEW)
    _seed(tracker, 9, deps=[3, 5, 77])              # nothing it names holds it
    tracker.block(1, by=2)                          # someone linked these two by hand already

    assert convert.link_stored_deps(project, tracker) == {"linked": 3, "failed": 0, "cancelled": 0}
    assert _writes(tracker) == [("link", "1", "4"), ("link", "1", "6"), ("link", "8", "2")]
    assert tracker.links == {"1": ["2", "4", "6"], "8": ["2"]}
    assert all(store.get_item("demo", i)["status"] == store.READY for i in ("1", "2", "9"))
    assert all(not _events(i, "link_failed") for i in ("1", "8", "9")) and store.get_project("demo")["deps_linked_at"]


def test_a_link_the_tracker_refuses_is_in_the_history_and_takes_a_ready_item_back(project, tracker):
    _seed(tracker, 1, deps=[2, 3])
    _seed(tracker, 2)
    _seed(tracker, 3)
    _seed(tracker, 4, deps=[2], status=store.FAILED)
    tracker.link_errors["2"] = "the token may not set dependencies"

    assert convert.link_stored_deps(project, tracker) == {"linked": 1, "failed": 2, "cancelled": 1}
    assert tracker.links == {"1": ["3"]}            # the one that could be set was
    [refusal] = _events(1, "link_failed")
    assert "#2" in refusal["message"] and "the token may not set dependencies" in refusal["message"]
    assert refusal["data"] == {"dependency": "2", "reason": "the token may not set dependencies"}
    # Back in the backlog: cancelled, and without the label that hands it to the agents.
    assert store.get_item("demo", "1")["status"] == store.CANCELLED and "factory" not in tracker.issues["1"].labels
    [cancelled] = _events(1, "cancelled")
    assert "#2" in cancelled["message"] and "#3" not in cancelled["message"]
    # An item that wasn't waiting for an agent is told the same and stays what it was.
    assert len(_events(4, "link_failed")) == 1 and store.get_item("demo", "4")["status"] == store.FAILED
    assert "factory" in tracker.issues["4"].labels
    assert store.get_project("demo")["deps_linked_at"]


def test_a_tracker_without_dependency_links_gets_the_same_treatment(project, tracker):
    tracker.can_depend = False
    _seed(tracker, 1, deps=[2])
    _seed(tracker, 2)

    assert convert.link_stored_deps(project, tracker) == {"linked": 0, "failed": 1, "cancelled": 1}
    assert "fake doesn't support dependencies" in _events(1, "link_failed")[0]["message"]
    assert store.get_item("demo", "1")["status"] == store.CANCELLED and store.get_item("demo", "2")["status"] == store.READY
    assert tracker.links == {} and store.get_project("demo")["deps_linked_at"]


def test_any_other_error_leaves_the_project_unconverted_and_the_next_run_finishes(project, tracker, monkeypatch):
    _seed(tracker, 1, deps=[4])
    _seed(tracker, 2, deps=[5])
    _seed(tracker, 3, deps=[4])
    _seed(tracker, 4)
    _seed(tracker, 5)
    tracker.link_errors["5"] = "no permission"
    add, down = tracker.add_dependency, [True]

    def add_dependency(issue_id, blocking_id):
        if down[0] and str(issue_id) == "3":
            raise http.HttpError(429, "rate limit exceeded", "https://t/3")
        add(issue_id, blocking_id)

    monkeypatch.setattr(tracker, "add_dependency", add_dependency)
    with pytest.raises(http.HttpError, match="429"):
        convert.link_stored_deps(project, tracker)
    assert "deps_linked_at" not in store.get_project("demo")
    assert tracker.links == {"1": ["4"]} and store.get_item("demo", "2")["status"] == store.CANCELLED

    # The next sync tries again: what was written is found and skipped, what was refused isn't told twice.
    down[0] = False
    assert convert.link_stored_deps(project, tracker) == {"linked": 1, "failed": 1, "cancelled": 0}
    assert _writes(tracker) == [("link", "1", "4"), ("link", "3", "4")] and tracker.links == {"1": ["4"], "3": ["4"]}
    assert len(_events(2, "link_failed")) == 1 and len(_events(2, "cancelled")) == 1
    assert store.get_project("demo")["deps_linked_at"]

    # Reading can fail as well as writing.
    store.update_project("demo", deps_linked_at=0)
    monkeypatch.setattr(tracker, "get_issue", lambda issue_id: (_ for _ in ()).throw(TimeoutError("timed out")))
    with pytest.raises(TimeoutError):
        convert.link_stored_deps(project, tracker)
    assert not store.get_project("demo")["deps_linked_at"]


# ---- the sync, which runs the conversion before it reads any link (factory/sync.py) ----

def test_a_line_in_the_description_without_a_link_holds_nothing(project, tracker):
    tracker.add(1, "First")
    tracker.add(2, "Second", "Depends on #1\n")          # the old way, and nobody linked the two in the tracker
    assert sync.sync_project(project, tracker)["new"] == 2
    assert store.get_item("demo", "2")["deps"] == [] and store.get_item("demo", "2")["body"] == "Depends on #1\n"
    assert tracker.links == {} and _writes(tracker) == []
    assert _started() == ["1", "2"]                      # it doesn't wait for the first one

    # The same for an issue put on the board the moment it is labelled.
    sync.queue_issue(store.get_project("demo"), tracker.add(3, "Third", "Blocked by: #1, #2"), tracker)
    assert store.get_item("demo", "3")["deps"] == [] and tracker.links == {}


def test_an_issue_that_waited_because_of_its_description_still_waits_after_the_first_sync_through_its_link(project, tracker):
    _seed(tracker, 1)
    _seed(tracker, 2, deps=[1])
    assert "deps_linked_at" not in project

    sync.sync_project(project, tracker)
    assert tracker.links == {"2": ["1"]} and _writes(tracker) == [("link", "2", "1")]
    assert store.get_item("demo", "2")["deps"] == ["1"] and store.get_item("demo", "2")["status"] == store.READY
    assert _started() == ["1"]                           # 2 waits, now because of the link

    # A second sync writes nothing to the tracker, also for a caller still holding the project as it was.
    add = tracker.add_dependency
    tracker.add_dependency = lambda *a: pytest.fail("the conversion ran twice")
    for stale_or_not in (project, store.get_project("demo")):
        sync.sync_project(stale_or_not, tracker)
    assert _writes(tracker) == [("link", "2", "1")] and store.get_item("demo", "2")["deps"] == ["1"] and _started() == []
    tracker.add_dependency = add

    # From here the link is all there is: a person removes it, and the line still in the description holds nothing.
    tracker.unblock(2, by=1)
    sync.sync_project(store.get_project("demo"), tracker)
    assert tracker.issues["2"].body == "Depends on #1\n" and store.get_item("demo", "2")["deps"] == [] and _started() == ["2"]


def test_a_sync_whose_conversion_is_cut_short_fails_and_leaves_the_stored_dependencies_as_they_are(project, tracker, monkeypatch):
    _seed(tracker, 1)
    _seed(tracker, 2, deps=[1])
    tracker.add(3, "Labelled since")
    add, down = tracker.add_dependency, [True]

    def add_dependency(issue_id, blocking_id):
        if down[0]:
            raise http.HttpError(503, "unavailable", "https://t/2")
        add(issue_id, blocking_id)

    monkeypatch.setattr(tracker, "add_dependency", add_dependency)
    with pytest.raises(http.HttpError, match="503"):
        sync.sync_project(project, tracker)
    with pytest.raises(http.HttpError, match="503"):
        sync.queue_issue(project, tracker.issues["3"], tracker)
    # Nothing was read from the tracker, where 2 has no link yet: it still waits, and nothing new was queued.
    assert store.get_item("demo", "2")["deps"] == ["1"] and store.get_item("demo", "3") is None
    assert tracker.links == {} and "deps_linked_at" not in store.get_project("demo") and "last_synced" not in store.get_project("demo")
    assert _started() == ["1"]

    down[0] = False
    assert sync.sync_project(project, tracker)["new"] == 1
    assert tracker.links == {"2": ["1"]} and store.get_item("demo", "2")["deps"] == ["1"] and store.get_project("demo")["deps_linked_at"]
