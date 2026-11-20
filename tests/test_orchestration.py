"""Tracker sync, dispatch, reaping, and pull-request feedback."""

import pytest

from factory import board, dispatch, planner, store, sync


class Sandboxes:
    """Stands in for AgentCore: records which sessions were started."""

    def __init__(self, fail=False):
        self.started, self.fail = [], fail

    def __call__(self, session_id, payload):
        if self.fail:
            raise RuntimeError("no capacity")
        self.started.append(payload)


def _projects():
    return {p["id"]: p for p in store.list_projects()}


def test_sync_queues_labelled_issues_and_tracks_closure(project, tracker):
    tracker.add(1, "Add login", "Depends on #2", priority=2)
    tracker.add(2, "Add users table", labels=["factory", "prd"])
    tracker.add(3, "Unrelated", labels=["bug"])
    assert sync.sync_project(project)["new"] == 2
    one, two = store.get_item("demo", "1"), store.get_item("demo", "2")
    assert (one["status"], one["deps"], one["priority"], one["kind"]) == (store.READY, ["2"], 2, "task")
    assert two["kind"] == "prd" and store.get_item("demo", "3") is None

    assert sync.sync_project(project)["new"] == 0                 # idempotent
    tracker.issues["2"].open = False
    tracker.issues["1"].labels.remove("factory")
    counts = sync.sync_project(project)
    assert counts["done"] == 1 and counts["cancelled"] == 1
    tracker.issues["1"].labels.append("factory")
    assert sync.sync_project(project)["requeued"] == 1
    assert store.get_item("demo", "1")["status"] == store.READY


def test_dispatch_honours_dependencies_and_the_agent_limit(project, tracker):
    tracker.add(1, "first")
    tracker.add(2, "needs first", "Blocked by #1")
    tracker.add(3, "third")
    tracker.add(4, "fourth")
    sync.sync_project(project)
    sandboxes = Sandboxes()

    assert dispatch.dispatch(_projects(), start=sandboxes) == 2   # max_agents = 2
    started = [p["item"]["item_id"] for p in sandboxes.started]
    assert started == ["1", "3"]                                  # 2 is blocked, 4 has no free slot
    payload = sandboxes.started[0]
    item = store.get_item("demo", "1")
    assert item["status"] == store.CLAIMED and payload["lock"] == {"owner": item["lock_owner"], "fence": 1, "slot": 0}
    assert board.IN_PROGRESS in tracker.issues["1"].labels
    assert dispatch.dispatch(_projects(), start=sandboxes) == 0   # nothing new while both slots are busy

    # Agent 1 finishes and its PR merges: the dependent task becomes eligible.
    store.update_locked("demo", "1", item["lock_owner"], 1, status=store.IN_REVIEW, release=True, pr_number=11)
    store.release_slot("demo", 0, item["lock_owner"])
    store.link_pr("demo", 11, "1")
    assert dispatch.dispatch(_projects(), start=sandboxes) == 1   # 4 takes the free slot; 2 still waits on the merge
    assert sandboxes.started[-1]["item"]["item_id"] == "4"
    sync.process_event(project, {"kind": "pr_closed", "pr_number": 11, "merged": True})
    assert store.get_item("demo", "1")["status"] == store.DONE
    four = store.get_item("demo", "4")
    store.update_locked("demo", "4", four["lock_owner"], 1, status=store.IN_REVIEW, release=True)
    store.release_slot("demo", 0, four["lock_owner"])
    assert dispatch.dispatch(_projects(), start=sandboxes) == 1
    assert sandboxes.started[-1]["item"]["item_id"] == "2"


def test_a_sandbox_that_fails_to_start_puts_the_item_back(project, tracker):
    tracker.add(1)
    sync.sync_project(project)
    assert dispatch.dispatch(_projects(), start=Sandboxes(fail=True)) == 0
    item = store.get_item("demo", "1")
    assert item["status"] == store.READY and "lock_owner" not in item and "no capacity" in item["error"]
    assert store.busy_slots("demo") == 0
    assert dispatch.dispatch(_projects(), start=Sandboxes()) == 1  # and it can be picked up again


def test_paused_projects_and_the_global_pause_start_nothing(project, tracker, monkeypatch):
    monkeypatch.setattr(dispatch, "start_agent", Sandboxes())
    tracker.add(1)
    store.set_paused(True)
    assert dispatch.tick().get("paused") is True and store.get_item("demo", "1") is None
    store.set_paused(False)
    store.update_project("demo", paused=True)
    assert dispatch.tick()["started"] == 0
    store.update_project("demo", paused=False)
    result = dispatch.tick()
    assert result["synced"] == 1 and result["started"] == 1


def test_a_project_with_no_token_limit_is_never_held_back_by_the_tokens_it_used(project, tracker):
    from factory.config import DEFAULTS, token_budget
    assert DEFAULTS["monthly_token_budget"] is None and token_budget(project) is None      # no limit unless one is set
    sandboxes = Sandboxes()
    tracker.add(1)
    sync.sync_project(project)
    store.add_usage("demo", 2_000_000_000, 500_000_000)
    assert dispatch.dispatch(_projects(), start=sandboxes) == 1                            # however much was used
    assert store.get_usage("demo")["input_tokens"] == 2_000_000_000                        # and it is still counted

    tracker.add(2)
    sync.sync_project(project)
    store.update_project("demo", monthly_token_budget=1000)                                # a number is enforced as before
    assert token_budget(store.get_project("demo")) == 1000
    assert dispatch.dispatch(_projects(), start=sandboxes) == 0
    for stored in (None, 0):                                                               # no limit, and the old way to write it
        store.update_project("demo", monthly_token_budget=1000)
        assert dispatch.dispatch(_projects(), start=sandboxes) == 0
        store.update_project("demo", monthly_token_budget=stored)
        assert token_budget(store.get_project("demo")) is None
    assert dispatch.dispatch(_projects(), start=sandboxes) == 1
    assert [p["item"]["item_id"] for p in sandboxes.started] == ["1", "2"]


def test_dead_agents_are_reaped_then_given_up_on(project, tracker):
    tracker.add(1)
    sync.sync_project(project)
    for attempt in (1, 2, 3):                                     # max_attempts defaults to 3
        claimed = store.claim_item("demo", "1", f"s{attempt}", ttl=-5)
        assert claimed["attempts"] == attempt
        assert dispatch.reap(_projects()) == 1
    item = store.get_item("demo", "1")
    assert item["status"] == store.FAILED and board.FAILED in tracker.issues["1"].labels
    assert set(store.finished_sessions()) == {"s1", "s2", "s3"}   # their sandboxes get shut down
    stopped = []
    assert dispatch.cleanup_sessions(stop=stopped.append) == 3 and store.finished_sessions() == []

    sync.process_event(project, {"kind": "command", "command": "retry", "number": 1, "is_pr": False, "user": "dana"})
    assert store.get_item("demo", "1")["status"] == store.READY and store.get_item("demo", "1")["attempts"] == 0


def test_review_and_ci_feedback_send_the_item_back_for_rework(project, tracker, monkeypatch):
    class Host:
        def review_feedback(self, pr, review_id):
            return "- app.py:3: handle the empty case"

        def failed_checks(self, sha):
            return "- unit: failure"

    monkeypatch.setattr(sync, "code_host", lambda p: Host())
    tracker.add(1)
    sync.sync_project(project)
    claimed = store.claim_item("demo", "1", "s1")
    store.update_locked("demo", "1", "s1", claimed["fence"], status=store.IN_REVIEW, release=True,
                        pr_number=5, branch="factory/1-do-a-thing")
    store.link_pr("demo", 5, "1")

    sync.process_event(project, {"kind": "review", "pr_number": 5, "review_id": 9, "user": "dana"})
    item = store.get_item("demo", "1")
    assert item["status"] == store.READY and item["rework_count"] == 1
    assert item["rework"]["branch"] == "factory/1-do-a-thing" and "empty case" in item["rework"]["feedback"]

    sandboxes = Sandboxes()
    dispatch.dispatch(_projects(), start=sandboxes)
    assert sandboxes.started[0]["item"]["rework"]["source"] == "review by dana"

    # Rework is capped so a PR can't bounce between CI and agents forever.
    for round_number in range(2, 5):
        held = store.get_item("demo", "1")
        store.update_locked("demo", "1", held["lock_owner"], held["fence"], status=store.IN_REVIEW, release=True)
        sync.process_event(project, {"kind": "ci_failed", "pr_numbers": [5], "sha": "abc"})
        if round_number <= 3:
            store.claim_item("demo", "1", f"s{round_number}")
    item = store.get_item("demo", "1")
    assert item["status"] == store.IN_REVIEW and item["rework_count"] == 3 and item["rework_exhausted"]
    assert any("won't try again" in text for _, text in tracker.comments)


def test_plan_validation_and_issue_creation(project, tracker):
    plan = [
        {"key": "api", "title": "Add endpoint", "description": "d", "acceptance_criteria": ["returns 200"], "depends_on": ["db"]},
        {"key": "db", "title": "Add table", "description": "d", "acceptance_criteria": ["migration runs"], "files": ["db.py"]},
    ]
    assert planner.validate(plan, 20) == []
    assert [t["key"] for t in planner.ordered(plan)] == ["db", "api"]
    assert "unknown key" in planner.validate([{**plan[0], "depends_on": ["nope"]}], 20)[0]
    cyclic = [{**plan[0]}, {**plan[1], "depends_on": ["api"]}]
    assert "cycle" in planner.validate(cyclic, 20)[0]
    assert "limit" in planner.validate(plan, 1)[0]
    assert planner.validate([{"key": "x"}], 20) and planner.validate("nope", 20)

    # A crash after the first issue must not duplicate it on retry.
    tracker.add(50, "PRD", labels=["factory", "prd"])
    created, saves = {}, []

    def crash_after_first(done):
        saves.append(dict(done))
        if len(saves) == 1:
            raise RuntimeError("sandbox died")

    with pytest.raises(RuntimeError):
        planner.create_issues(project, "50", plan, tracker, created, crash_after_first)
    planner.create_issues(project, "50", plan, tracker, dict(saves[0]), saves.append)
    final = saves[-1]
    assert len(tracker.issues) == 3 and set(final) == {"db", "api"}
    api = tracker.issues[final["api"]]
    assert f"Depends on #{final['db']}" in api.body and "Part of #50" in api.body and api.labels == [board.PROPOSED]

    # Proposed tasks don't run until approved; approval releases them in dependency order.
    sync.sync_project(project)
    store.update_unlocked("demo", "50", (store.READY,), status=store.PLANNED, plan_issues=final)
    assert store.get_item("demo", final["api"]) is None
    sync.process_event(project, {"kind": "command", "command": "approve", "number": 50, "is_pr": False, "user": "dana"})
    assert store.get_item("demo", final["api"])["deps"] == [final["db"]]
    sandboxes = Sandboxes()
    dispatch.dispatch({p["id"]: p for p in store.list_projects()}, start=sandboxes)
    assert [p["item"]["item_id"] for p in sandboxes.started] == [final["db"]]


def test_conflicts_are_noticed_once_and_cleared_when_the_pull_request_merges_cleanly(project, tracker, monkeypatch):
    state = {"mergeable": None, "head": "h1", "base": "b1", "calls": 0}

    class Host:
        def call(self, method, path):
            state["calls"] += 1
            assert (method, path) == ("GET", "/pulls/5")
            return {"state": "open", "mergeable": state["mergeable"], "head": {"sha": state["head"]},
                    "base": {"sha": state["base"], "ref": "main"}}, {}

    monkeypatch.setattr(sync, "code_host", lambda p: Host())
    tracker.add(1)
    sync.sync_project(project)
    assert sync.check_conflicts(project) == 0 and state["calls"] == 0     # nothing in review: GitHub isn't asked

    def in_review():
        claimed = store.claim_item("demo", "1", "s1")
        store.update_locked("demo", "1", "s1", claimed["fence"], status=store.IN_REVIEW, release=True,
                            pr_number=5, branch="factory/1-do-a-thing", rework=None)

    in_review()
    assert sync.check_conflicts(project) == 0 and "conflicted" not in store.get_item("demo", "1")   # still computing
    state["mergeable"] = True
    assert sync.check_conflicts(project) == 0

    state["mergeable"] = False
    assert sync.check_conflicts(project) == 1
    item = store.get_item("demo", "1")
    assert item["status"] == store.READY and item["conflicted"] and item["rework_count"] == 1
    assert "conflict" in [e["kind"] for e in store.list_events("demo", "1")]

    # The agent came back without fixing it (same branch tip, same base): it isn't asked again...
    in_review()
    assert sync.check_conflicts(project) == 0 and store.get_item("demo", "1")["status"] == store.IN_REVIEW
    # ...until the base branch moves again.
    state["base"] = "b2"
    assert sync.check_conflicts(project) == 1
    in_review()
    state["mergeable"], state["head"] = True, "h2"
    assert sync.check_conflicts(project) == 0
    assert "conflicted" not in store.get_item("demo", "1")

    # With automatic resolution off, the conflict is still flagged for a person.
    store.update_project("demo", resolve_conflicts=False)
    state["mergeable"], state["base"] = False, "b3"
    assert sync.check_conflicts(store.get_project("demo")) == 0
    flagged = store.get_item("demo", "1")
    assert flagged["status"] == store.IN_REVIEW and flagged["conflicted"]


def test_merging_the_pull_request_of_a_cancelled_item_still_marks_it_done(project, tracker):
    tracker.add(1)
    sync.sync_project(project)
    claimed = store.claim_item("demo", "1", "s1")
    store.update_locked("demo", "1", "s1", claimed["fence"], status=store.IN_REVIEW, release=True,
                        pr_number=5, branch="factory/1-do-a-thing")
    store.link_pr("demo", 5, "1")
    assert sync.cancel(project, "1", "moved back to the backlog")
    assert store.get_item("demo", "1")["status"] == store.CANCELLED

    sync.process_event(project, {"kind": "pr_closed", "pr_number": 5, "merged": True})
    assert store.get_item("demo", "1")["status"] == store.DONE
    assert "pull request #5 merged" in [e["message"] for e in store.list_events("demo", "1")]
    # Closing a cancelled item's pull request without merging changes nothing.
    tracker.add(2)
    sync.sync_project(project)
    claimed = store.claim_item("demo", "2", "s2")
    store.update_locked("demo", "2", "s2", claimed["fence"], status=store.IN_REVIEW, release=True, pr_number=6, branch="b")
    store.link_pr("demo", 6, "2")
    sync.cancel(project, "2", "moved back to the backlog")
    sync.process_event(project, {"kind": "pr_closed", "pr_number": 6, "merged": False})
    assert store.get_item("demo", "2")["status"] == store.CANCELLED


def test_part_of_a_plan_can_be_released_and_the_rest_later(project, tracker):
    tracker.add(1, "PRD", labels=("factory", "prd"))
    sync.sync_project(project)
    for n in (10, 11, 12):
        tracker.add(n, f"Sub-task {n}", labels=("factory:proposed",))
    store.update_unlocked("demo", "1", (store.READY,), status=store.PLANNED, plan_issues={"a": "10", "b": "11", "c": "12"})
    prd = store.get_item("demo", "1")
    assert sync.approve_plan(project, prd, ["10", "12"]) == 2
    assert {i["item_id"] for i in store.list_items("demo")} == {"1", "10", "12"}
    assert "factory:proposed" in tracker.issues["11"].labels and "factory" not in tracker.issues["11"].labels
    assert sync.approve_plan(project, prd) == 3 and store.get_item("demo", "11")["status"] == store.READY


def test_the_merge_queue_merges_what_it_can_and_has_agents_resolve_conflicts(project, tracker, monkeypatch):
    from factory import http
    prs = {5: {"mergeable": True, "head": "h5", "base": "b1"}, 6: {"mergeable": False, "head": "h6", "base": "b1"},
           7: {"mergeable": True, "head": "h7", "base": "b1"}}
    merged, refuse = [], set()

    class Host:
        def call(self, method, path, body=None):
            number = int(path.split("/")[2])
            pr = prs[number]
            if method == "PUT":
                if number in refuse:
                    raise http.HttpError(405, '{"message": "Required status check is failing"}', "u")
                merged.append((number, body["merge_method"]))
                pr["merged"] = True
                return {}, {}
            return {"state": "closed" if pr.get("merged") else "open", "merged": bool(pr.get("merged")), "mergeable": pr["mergeable"],
                    "head": {"sha": pr["head"]}, "base": {"sha": pr["base"], "ref": "main"}}, {}

    monkeypatch.setattr(sync, "code_host", lambda p: Host())
    assert sync.merge_queue(project) == {"merged": [], "fixing": [], "waiting": [], "stopped": []}     # nothing queued

    def in_review(item_id, number):
        claimed = store.claim_item("demo", item_id, f"s{item_id}")
        store.update_locked("demo", item_id, f"s{item_id}", claimed["fence"], status=store.IN_REVIEW, release=True,
                            pr_number=number, branch=f"factory/{item_id}", rework=None)
        store.link_pr("demo", number, item_id)

    for item_id, number in (("1", 5), ("2", 6), ("3", 7)):
        tracker.add(int(item_id))
        sync.sync_project(project)
        in_review(item_id, number)
        store.update_unlocked("demo", item_id, (store.IN_REVIEW,), automerge="squash")
    refuse.add(7)

    # One pass: the clean one merges, the conflicted one goes to an agent, the refused one needs a person.
    assert sync.merge_queue(project) == {"merged": ["1"], "fixing": ["2"], "waiting": [], "stopped": ["3"]}
    assert merged == [(5, "squash")] and store.get_item("demo", "1")["status"] == store.DONE
    fixing = store.get_item("demo", "2")
    assert fixing["status"] == store.READY and fixing["automerge"] == "squash" and fixing["rework"]["source"] == "merge conflict"
    refused = store.get_item("demo", "3")
    assert refused["status"] == store.IN_REVIEW and "automerge" not in refused
    assert any("Required status check is failing" in e["message"] for e in store.list_events("demo", "3"))

    # While the agent works, the item just waits in the queue.
    assert sync.merge_queue(project) == {"merged": [], "fixing": ["2"], "waiting": [], "stopped": []}
    # The agent pushed a fix: once GitHub has worked out that it merges, it is merged.
    in_review("2", 6)
    prs[6].update(head="h6b", mergeable=None)
    assert sync.merge_queue(project)["waiting"] == ["2"]
    prs[6]["mergeable"] = True
    assert sync.merge_queue(project)["merged"] == ["2"]
    done = store.get_item("demo", "2")
    assert done["status"] == store.DONE and "automerge" not in done and "conflicted" not in done

    # An agent that comes back without resolving the conflict isn't asked again: the item needs a person.
    tracker.add(4)
    sync.sync_project(project)
    in_review("4", 8)
    prs[8] = {"mergeable": False, "head": "h8", "base": "b2"}
    store.update_unlocked("demo", "4", (store.IN_REVIEW,), automerge="merge")
    assert sync.merge_queue(project)["fixing"] == ["4"]
    in_review("4", 8)
    assert sync.merge_queue(project)["stopped"] == ["4"]
    stuck = store.get_item("demo", "4")
    assert stuck["status"] == store.IN_REVIEW and stuck["conflicted"] and "automerge" not in stuck
