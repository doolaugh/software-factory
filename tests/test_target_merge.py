"""The review gate, conflict rework, the merge queue and issue closing for a pull request
whose base is the branch its item targets, which need not be the project's base branch.

Every flow runs twice: for an item that targets `try-x`, and for one with no target of its
own, which goes to the project's `main` exactly as it did before there were targets."""

import pytest

from factory import http, store, sync
from factory.trackers.github import GitHub

# (the item's `target_branch`, the branch its pull request goes into, the branch nothing may name)
TARGETS = [pytest.param("try-x", "try-x", "main", id="targets try-x"),
           pytest.param(None, "main", "try-x", id="no target of its own")]


class Host(GitHub):
    """GitHub with the network taken out: `call` answers from `prs` and records what was asked.

    `prs` is {number: {"mergeable", "head", "base", "ref"}}; a `ref` of None is a pull request
    GitHub describes without naming its base branch. `writes` is every call that changes something."""

    def __init__(self):
        super().__init__("acme/demo", "token")
        self.prs, self.writes, self.refuse = {}, [], set()
        self.ci = {"runs": [], "statuses": []}

    def call(self, method, path, body=None, absolute=False):
        if method != "GET":
            self.writes.append((method, path, body))
        if (method, path) == ("POST", "/pulls"):
            number = 40 + len(self.prs)
            self.prs[number] = {"mergeable": True, "head": "h1", "base": "b1", "ref": body["base"]}
            return {"number": number, "html_url": f"https://github.com/acme/demo/pull/{number}"}, {}
        if path.startswith("/commits/"):
            return ({"check_runs": self.ci["runs"]} if "check-runs" in path else {"statuses": self.ci["statuses"]}), {}
        number = int(path.split("/")[2])
        pr = self.prs[number]
        if method == "PUT":
            assert path == f"/pulls/{number}/merge"
            if number in self.refuse:
                raise http.HttpError(405, '{"message": "Base branch was modified"}', "u")
            pr["merged"] = True
            return {}, {}
        base = {"sha": pr["base"], **({"ref": pr["ref"]} if pr.get("ref") else {})}
        return {"state": "closed" if pr.get("merged") else "open", "merged": bool(pr.get("merged")),
                "mergeable": pr["mergeable"], "head": {"sha": pr["head"]}, "base": base}, {}


@pytest.fixture
def host(monkeypatch):
    fake = Host()
    monkeypatch.setattr(sync, "code_host", lambda p: fake)
    return fake


def queued(tracker, item_id, target_branch):
    """An issue and its item, made directly: what a sync stores for an issue labelled `base:<target_branch>`."""
    issue = tracker.add(int(item_id))
    store.upsert_item("demo", item_id, {
        "title": issue.title, "body": issue.body, "url": issue.url, "labels": issue.labels, "priority": 5, "kind": "task",
        **({"target_branch": target_branch} if target_branch else {})})


def in_review(item_id, number=None, **attrs):
    """An agent took the item and handed it back in review, with pull request `number` if it opened one."""
    claimed = store.claim_item("demo", item_id, f"s{item_id}")
    store.update_locked("demo", item_id, f"s{item_id}", claimed["fence"], status=store.IN_REVIEW, release=True,
                        branch=f"factory/{item_id}", rework=None, **({"pr_number": number} if number else {}), **attrs)
    if number:
        store.link_pr("demo", number, item_id)
    return store.get_item("demo", item_id)


def messages(item_id, kind):
    return [e["message"] for e in store.list_events("demo", item_id) if e["kind"] == kind]


def closed_by_the_factory(tracker, item_id, number):
    return (not tracker.issues[item_id].open and (item_id, "completed") in tracker.closed
            and (item_id, f"Closed: pull request #{number} was merged.") in tracker.comments)


@pytest.mark.parametrize("target_branch, base, other", TARGETS)
def test_approving_at_the_review_gate_opens_the_pull_request_against_the_branch_the_item_targets(
        project, tracker, host, target_branch, base, other):
    store.update_project("demo", approve_before_pr=True)
    project = store.get_project("demo")
    queued(tracker, "1", target_branch)
    item = in_review("1", pending_pr={"title": "Do a thing (#1)", "body": "Did it."})      # the agent recorded no base

    pr = sync.open_pending_pr(project, item, "approved in the desktop app")

    assert host.writes == [("POST", "/pulls", {"title": "Do a thing (#1)", "body": "Did it.", "head": "factory/1",
                                               "base": base, "draft": False})]
    opened = store.get_item("demo", "1")
    assert opened["status"] == store.IN_REVIEW and opened["pr_number"] == pr["number"] and "pending_pr" not in opened
    assert store.item_for_pr("demo", pr["number"])["item_id"] == "1"

    # The base the agent prepared the pull request for is the one used, whatever the item targets now.
    queued(tracker, "2", target_branch)
    item = in_review("2", pending_pr={"title": "t", "body": "b", "base": "release-2"})
    sync.open_pending_pr(project, item, "approved")
    assert host.writes[-1][2]["base"] == "release-2"


@pytest.mark.parametrize("target_branch, base, other", TARGETS)
def test_a_conflict_is_recorded_against_the_pull_requests_base_and_the_agent_is_told_to_merge_that_branch(
        project, tracker, host, target_branch, base, other):
    queued(tracker, "1", target_branch)
    in_review("1", 5)
    host.prs[5] = {"mergeable": False, "head": "h5", "base": "b1", "ref": base}

    assert sync.check_conflicts(project) == 1

    assert messages("1", "conflict") == [f"pull request #5 conflicts with {base}"]
    item = store.get_item("demo", "1")
    assert item["status"] == store.READY and item["conflicted"] and item["rework"]["source"] == "merge conflict"
    feedback = item["rework"]["feedback"]
    assert f"`git merge origin/{base}`" in feedback and f"cleanly into `{base}`" in feedback and other not in feedback

    # The agent merged the branch in: the flag goes, and nothing more is asked of anyone.
    in_review("1", 5)
    host.prs[5].update(mergeable=True, head="h5b")
    assert sync.check_conflicts(project) == 0 and "conflicted" not in store.get_item("demo", "1")
    assert host.writes == []


@pytest.mark.parametrize("target_branch, base, other", TARGETS)
def test_a_pull_request_that_does_not_name_its_base_is_taken_to_go_into_the_branch_the_item_targets(
        project, tracker, host, target_branch, base, other):
    queued(tracker, "1", target_branch)
    queued(tracker, "2", target_branch)
    in_review("1", 5)
    in_review("2", 6)
    host.prs.update({5: {"mergeable": False, "head": "h5", "base": "b1", "ref": None},
                     6: {"mergeable": False, "head": "h6", "base": "b1", "ref": None}})
    store.update_unlocked("demo", "2", (store.IN_REVIEW,), automerge="squash")

    assert sync.merge_queue(project)["fixing"] == ["2"]         # the merge queue's own conflict handling...
    assert sync.check_conflicts(project) == 1                   # ...and the sync's

    for item_id, number in (("1", 5), ("2", 6)):
        assert messages(item_id, "conflict") == [f"pull request #{number} conflicts with {base}"]
        feedback = store.get_item("demo", item_id)["rework"]["feedback"]
        assert f"`git merge origin/{base}`" in feedback and other not in feedback


@pytest.mark.parametrize("target_branch, base, other", TARGETS)
def test_auto_merge_merges_a_clean_pull_request_into_the_target_branch_and_closes_its_issue(
        project, tracker, host, target_branch, base, other):
    queued(tracker, "1", target_branch)
    in_review("1", 5)
    host.prs[5] = {"mergeable": True, "head": "h5", "base": "b1", "ref": base}
    host.ci["runs"] = [{"status": "completed", "conclusion": "success"}]

    # Off, which is the default: the pull request waits for a person, whatever it targets.
    assert sync.auto_merge(project) == {"queued": [], "unknown": []}
    assert sync.merge_queue(project)["merged"] == [] and host.writes == []

    store.update_project("demo", auto_merge=True)
    project = store.get_project("demo")
    host.ci["runs"] = [{"status": "in_progress", "conclusion": None}]       # the repository's CI decides, as for any base
    assert sync.auto_merge(project)["queued"] == []
    host.ci["runs"] = [{"status": "completed", "conclusion": "success"}]
    assert sync.auto_merge(project)["queued"] == ["1"]
    assert sync.merge_queue(project) == {"merged": ["1"], "fixing": [], "waiting": [], "stopped": []}

    assert host.writes == [("PUT", "/pulls/5/merge", {"merge_method": "squash"})]
    done = store.get_item("demo", "1")
    assert done["status"] == store.DONE and done["merged"] is True and done["issue_closed"] and "automerge" not in done
    assert done.get("target_branch") == target_branch            # still says where the work went
    # GitHub closes an issue itself only for a merge into the default branch: the factory does it.
    assert closed_by_the_factory(tracker, "1", 5)


@pytest.mark.parametrize("target_branch, base, other", TARGETS)
def test_a_pull_request_that_becomes_ready_is_merged_at_once_whatever_its_base(project, tracker, host, target_branch, base, other):
    store.update_project("demo", auto_merge=True)
    project = store.get_project("demo")
    queued(tracker, "1", target_branch)
    in_review("1", 5)
    host.prs[5] = {"mergeable": None, "head": "h5", "base": "b1", "ref": base}

    event = {"kind": "pr_ready", "pr_numbers": [5]}
    assert sync.process_event(project, event) == {**event, "attempt": 1}    # GitHub hasn't worked out whether it merges
    host.prs[5]["mergeable"] = True
    assert sync.process_event(project, {**event, "attempt": 1}) is None

    assert host.writes == [("PUT", "/pulls/5/merge", {"merge_method": "squash"})]
    assert store.get_item("demo", "1")["status"] == store.DONE and closed_by_the_factory(tracker, "1", 5)


@pytest.mark.parametrize("target_branch, base, other", TARGETS)
def test_the_merge_queue_has_a_conflict_with_the_target_branch_resolved_and_merges_on_a_later_pass(
        project, tracker, host, target_branch, base, other):
    queued(tracker, "1", target_branch)
    in_review("1", 5)
    host.prs[5] = {"mergeable": False, "head": "h5", "base": "b1", "ref": base}
    store.update_unlocked("demo", "1", (store.IN_REVIEW,), automerge="merge")

    assert sync.merge_queue(project) == {"merged": [], "fixing": ["1"], "waiting": [], "stopped": []}
    fixing = store.get_item("demo", "1")
    assert fixing["status"] == store.READY and fixing["automerge"] == "merge" and fixing["conflicted"]
    assert fixing["rework"]["source"] == "merge conflict" and fixing["rework"]["pr_number"] == 5
    assert f"`git merge origin/{base}`" in fixing["rework"]["feedback"] and other not in fixing["rework"]["feedback"]
    assert messages("1", "conflict") == [f"pull request #5 conflicts with {base}"]

    # While the agent works it stays queued; once its merge of the target branch is pushed and
    # GitHub agrees that it merges, the next pass merges it.
    assert sync.merge_queue(project)["fixing"] == ["1"] and host.writes == []
    in_review("1", 5)
    host.prs[5].update(head="h5b", mergeable=None)
    assert sync.merge_queue(project)["waiting"] == ["1"]
    host.prs[5]["mergeable"] = True
    assert sync.merge_queue(project) == {"merged": ["1"], "fixing": [], "waiting": [], "stopped": []}

    assert host.writes == [("PUT", "/pulls/5/merge", {"merge_method": "merge"})]
    done = store.get_item("demo", "1")
    assert done["status"] == store.DONE and done["merged"] is True and done["issue_closed"]
    assert not {"automerge", "conflicted", "conflict_key", "conflict_sent", "rework"} & set(done)
    assert closed_by_the_factory(tracker, "1", 5)


@pytest.mark.parametrize("target_branch, base, other", TARGETS)
def test_an_agent_that_cannot_resolve_the_conflict_leaves_the_queue_naming_the_branch(project, tracker, host, target_branch, base, other):
    queued(tracker, "1", target_branch)
    in_review("1", 5)
    host.prs[5] = {"mergeable": False, "head": "h5", "base": "b1", "ref": base}
    store.update_unlocked("demo", "1", (store.IN_REVIEW,), automerge="squash")
    assert sync.merge_queue(project)["fixing"] == ["1"]

    in_review("1", 5)                                             # back with the same branch tip and the same base
    assert sync.merge_queue(project)["stopped"] == ["1"]
    assert messages("1", "automerge") == [f"left the merge queue: an agent couldn't resolve its conflict with {base}"]
    stuck = store.get_item("demo", "1")
    assert stuck["status"] == store.IN_REVIEW and stuck["conflicted"] and "automerge" not in stuck


@pytest.mark.parametrize("target_branch, base, other", TARGETS)
def test_a_merged_pull_request_finishes_its_item_and_the_factory_closes_the_issue_itself(project, tracker, host, target_branch, base, other):
    queued(tracker, "1", target_branch)
    in_review("1", 5)

    sync.process_event(project, {"kind": "pr_closed", "pr_number": 5, "merged": True})

    done = store.get_item("demo", "1")
    assert done["status"] == store.DONE and done["merged"] is True and done["issue_closed"]
    assert messages("1", "done") == ["pull request #5 merged"]
    assert closed_by_the_factory(tracker, "1", 5)
    assert host.writes == []                                     # the webhook path asks nothing of the code host

    # Closed without merging: the item is taken back and its issue stays open, as for any pull request.
    queued(tracker, "2", target_branch)
    in_review("2", 6)
    sync.process_event(project, {"kind": "pr_closed", "pr_number": 6, "merged": False})
    assert store.get_item("demo", "2")["status"] == store.CANCELLED and tracker.issues["2"].open
