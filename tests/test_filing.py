"""Filing an issue that waits for others: created, then linked, then handed to the agents."""

import pytest

from factory import board, filing


@pytest.fixture
def creates(tracker, monkeypatch):
    """Every `create_issue` call the tracker got, as it was called."""
    calls, create = [], tracker.create_issue

    def create_issue(title, body, labels, parent_id=None):
        calls.append({"title": title, "body": body, "labels": list(labels), "parent_id": parent_id})
        return create(title, body, labels, parent_id=parent_id)

    monkeypatch.setattr(tracker, "create_issue", create_issue)
    return calls


def test_an_issue_with_dependencies_is_created_then_linked_and_only_then_handed_over(tracker, creates):
    tracker.add(1, "First")
    tracker.add(2, "Also first")
    filed = filing.file_issue(tracker, "Second", "Do it.", ["prd"], hand_over="factory", deps=["1", "2"])
    assert tracker.log == [("create", "101"), ("link", "101", "1"), ("link", "101", "2"), ("label", "101", "factory")]
    assert [call["labels"] for call in creates] == [["prd"]]   # nothing to pick it up by until it is linked
    assert filed.issue is tracker.issues["101"] and filed.issue.labels == ["prd", "factory"]
    assert (filed.handed_over, filed.linked, filed.failed, filed.refused) == (True, ["1", "2"], {}, "")
    assert [i.id for i in tracker.blocked_by(filed.issue)] == ["1", "2"]


def test_a_dependency_named_twice_is_linked_once_and_the_hand_over_label_never_goes_on_at_creation(tracker, creates):
    tracker.add(7)
    filed = filing.file_issue(tracker, "Second", "", ["factory", "prd"], hand_over="factory", deps=(7, "7"), parent_id="5")
    assert tracker.log == [("create", "101"), ("link", "101", "7"), ("label", "101", "factory")]
    assert creates == [{"title": "Second", "body": "", "labels": ["prd"], "parent_id": "5"}]
    assert filed.handed_over and filed.linked == ["7"]


def test_an_issue_without_dependencies_is_created_once_with_the_hand_over_label(tracker, creates):
    filed = filing.file_issue(tracker, "Alone", "Do it.", ["prd"], hand_over=board.PROPOSED, parent_id="5")
    assert tracker.log == [("create", "101")]
    assert creates == [{"title": "Alone", "body": "Do it.", "labels": [board.PROPOSED, "prd"], "parent_id": "5"}]
    assert (filed.issue.id, filed.handed_over, filed.linked, filed.failed, filed.refused) == ("101", True, [], {}, "")


def test_an_issue_filed_with_no_hand_over_label_is_not_handed_over(tracker, creates):
    tracker.add(1)
    plain = filing.file_issue(tracker, "For the backlog", "", ["prd"])
    waiting = filing.file_issue(tracker, "For the backlog, after the first", "", [], deps=["1"])
    assert [call["labels"] for call in creates] == [["prd"], []]
    assert tracker.log == [("create", "101"), ("create", "102"), ("link", "102", "1")]
    assert (plain.handed_over, waiting.handed_over, waiting.linked, waiting.failed) == (False, False, ["1"], {})


def test_an_issue_missing_one_of_its_links_stays_filed_and_is_not_handed_over(tracker):
    tracker.add(1)
    tracker.add(2)
    tracker.link_errors["1"] = "the token may not link issues"
    filed = filing.file_issue(tracker, "Second", "Do it.", ["prd"], hand_over="factory", deps=["1", "2"])
    assert tracker.issues["101"] is filed.issue and filed.issue.labels == ["prd"]
    assert tracker.log == [("create", "101"), ("link", "101", "2")]
    assert (filed.handed_over, filed.linked, filed.failed, filed.refused) == (False, ["2"], {"1": "the token may not link issues"}, "")


def test_on_a_tracker_without_dependency_links_the_issue_is_filed_and_not_handed_over(tracker):
    tracker.add(1)
    tracker.can_depend = False
    filed = filing.file_issue(tracker, "Second", "Do it.", [], hand_over="factory", deps=["1"])
    assert tracker.issues["101"] is filed.issue and filed.issue.labels == [] and tracker.log == [("create", "101")]
    assert (filed.handed_over, filed.linked, filed.failed) == (False, [], {"1": "fake doesn't support dependencies"})


def test_a_link_that_fails_for_any_other_reason_is_reported_with_it(tracker, monkeypatch):
    tracker.add(1)
    tracker.add(2)
    link = tracker.add_dependency

    def add_dependency(issue_id, blocking_id):
        if blocking_id == "2":
            raise TimeoutError("the tracker did not answer")
        link(issue_id, blocking_id)

    monkeypatch.setattr(tracker, "add_dependency", add_dependency)
    filed = filing.file_issue(tracker, "Third", "", ["prd"], hand_over="factory", deps=["1", "2", "99"])
    assert filed.issue.labels == ["prd"] and not filed.handed_over and filed.linked == ["1"]
    assert filed.failed == {"2": "TimeoutError: the tracker did not answer", "99": "there is no issue #99"}


def test_a_refused_hand_over_label_is_reported_and_the_issue_is_still_returned(tracker, monkeypatch):
    tracker.add(1)

    def add_label(issue_id, label):
        raise PermissionError("the token may not label issues")

    monkeypatch.setattr(tracker, "add_label", add_label)
    filed = filing.file_issue(tracker, "Second", "", ["prd"], hand_over="factory", deps=["1"])
    assert filed.issue.id == "101" and filed.issue.labels == ["prd"] and tracker.log == [("create", "101"), ("link", "101", "1")]
    assert (filed.handed_over, filed.linked, filed.failed) == (False, ["1"], {})
    assert filed.refused == "PermissionError: the token may not label issues"


def test_an_issue_that_cannot_be_created_raises_and_nothing_else_is_tried(tracker, monkeypatch):
    tracker.add(1)

    def create_issue(title, body, labels, parent_id=None):
        raise RuntimeError("the tracker is down")

    monkeypatch.setattr(tracker, "create_issue", create_issue)
    with pytest.raises(RuntimeError, match="the tracker is down"):
        filing.file_issue(tracker, "Second", "", [], hand_over="factory", deps=["1"])
    assert tracker.log == []


@pytest.mark.parametrize("deps", [(), ("1",), ("1", "2")])
def test_the_body_reaches_the_tracker_exactly_as_given(tracker, creates, deps):
    tracker.add(1)
    tracker.add(2)
    body = "Let people pay.\n\n### Acceptance criteria\n- [ ] A card is charged\n\n  trailing space and no last line  "
    filed = filing.file_issue(tracker, "Checkout", body, ["prd"], hand_over="factory", deps=deps)
    assert [call["body"] for call in creates] == [body] and filed.issue.body == body
