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
    tracker.add(1, "Add login", priority=2)
    tracker.add(2, "Add users table", labels=["factory", "prd"])
    tracker.add(3, "Unrelated", labels=["bug"])
    tracker.block(1, by=2)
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
    tracker.add(2, "needs first")
    tracker.add(3, "third")
    tracker.add(4, "fourth")
    tracker.block(2, by=1)
    sync.sync_project(project)
    sandboxes = Sandboxes()

    assert dispatch.dispatch(_projects(), start=sandboxes) == 2   # max_agents = 2
    started = [p["item"]["item_id"] for p in sandboxes.started]
    assert started == ["1", "3"]                                  # 2 is blocked, 4 has no free slot
    payload = sandboxes.started[0]
    item = store.get_item("demo", "1")
    assert item["status"] == store.CLAIMED and payload["lock"] == {"owner": item["lock_owner"], "fence": 1, "slot": 0}
    assert item["slot"] == payload["lock"]["slot"]                # the slot is on the item, for whoever stops the agent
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


def _started(sandboxes=None):
    """Run the dispatcher once; the ids of the items it started an agent for."""
    sandboxes = sandboxes or Sandboxes()
    dispatch.dispatch(_projects(), start=sandboxes)
    return [p["item"]["item_id"] for p in sandboxes.started]


def test_a_link_set_in_the_tracker_holds_a_queued_issue_from_the_next_sync_and_removing_it_releases_it(project, tracker):
    store.update_project("demo", max_agents=5)
    tracker.add(1, "first")
    tracker.add(2, "second")
    tracker.add(3, "third")
    sync.sync_project(project)
    assert store.get_item("demo", "2")["deps"] == []

    tracker.block(2, by=1)                                        # someone links them in the tracker
    tracker.block(3, by=2)
    assert store.get_item("demo", "2")["deps"] == []              # nothing changes before a sync
    sync.sync_project(project)
    assert store.get_item("demo", "2")["deps"] == ["1"] and store.get_item("demo", "3")["deps"] == ["2"]
    assert all(store.get_item("demo", i)["status"] == store.READY for i in "123")
    assert _started() == ["1"]

    # A sync refreshes what an item waits for without touching one an agent holds.
    held = store.get_item("demo", "1")
    tracker.block(1, by=3)
    tracker.unblock(2, by=1)
    sync.sync_project(project)
    after = store.get_item("demo", "1")
    assert (after["status"], after["lock_owner"], after["fence"]) == (store.CLAIMED, held["lock_owner"], held["fence"])
    assert store.get_item("demo", "2")["deps"] == []
    assert _started() == ["2"]                                    # released; 3 still waits for it


def test_a_linked_issue_waits_for_one_that_is_not_an_item_until_that_is_closed(project, tracker):
    tracker.add(1, "needs the other team")
    tracker.add(2, "needs something nobody handed over")
    tracker.add(3, "in the backlog", labels=[])
    tracker.add_outside("acme/other#9")                           # outside what this tracker lists: another repository
    tracker.block(1, by="acme/other#9")
    tracker.block(2, by=3)
    sync.sync_project(project)
    assert store.get_item("demo", "1")["deps"] == ["acme/other#9"] and store.get_item("demo", "2")["deps"] == ["3"]
    assert store.get_item("demo", "3") is None and store.get_item("demo", "acme/other#9") is None
    # What the tracker said about each of them is kept with the item, for the board and the CLI to show.
    assert store.get_item("demo", "1")["deps_info"] == {
        "acme/other#9": {"title": "Somewhere else", "url": "https://elsewhere/acme/other#9", "open": True}}
    assert store.get_item("demo", "2")["deps_info"] == {"3": {"title": "in the backlog", "url": "https://t/3", "open": True}}
    assert _started() == []

    tracker.outside["acme/other#9"].open = False
    assert _started() == ["1"]
    tracker.issues["3"].open = False
    assert _started() == ["2"]
    sync.sync_project(project)                                    # a closed blocking issue is still linked, and still finished
    assert store.get_item("demo", "2")["deps"] == ["3"] and store.get_item("demo", "2")["deps_info"]["3"]["open"] is False


def test_links_that_cannot_be_read_keep_what_is_stored_and_queue_nothing_new(project, tracker, monkeypatch):
    tracker.add(1, "first")
    tracker.add(2, "second")
    tracker.block(2, by=1)
    sync.sync_project(project)
    assert store.get_item("demo", "2")["deps"] == ["1"]

    read, down = tracker.blocked_by, [True]

    def blocked_by(issue):
        if down[0]:
            raise TimeoutError("the tracker timed out")
        return read(issue)

    monkeypatch.setattr(tracker, "blocked_by", blocked_by)
    tracker.unblock(2, by=1)                                      # not that anyone can tell
    tracker.issues["2"].title = "second, renamed"
    tracker.add(3, "new")
    assert sync.sync_project(project) == {"new": 0, "done": 0, "cancelled": 0, "requeued": 0}
    two = store.get_item("demo", "2")
    assert two["deps"] == ["1"] and two["title"] == "second, renamed" and two["status"] == store.READY
    assert two["deps_info"] == {"1": {"title": "first", "url": "https://t/1", "open": True}}
    assert store.get_item("demo", "1")["deps"] == []
    assert store.get_item("demo", "3") is None and store.list_events("demo", "3") == []
    assert _started() == ["1"]                                    # 2 goes on waiting

    # The same when an issue is put on the board the moment it is labelled.
    with pytest.raises(sync.LinksUnread, match="the tracker timed out"):
        sync.queue_issue(project, tracker.issues["3"], tracker)
    sync.queue_issue(project, tracker.issues["2"], tracker)
    assert store.get_item("demo", "3") is None and store.get_item("demo", "2")["deps"] == ["1"]

    down[0] = False
    assert sync.sync_project(project)["new"] == 1
    assert store.get_item("demo", "2")["deps"] == [] and store.get_item("demo", "3")["status"] == store.READY
    assert store.get_item("demo", "2")["deps_info"] == {}


def test_a_tracker_without_dependency_links_gives_an_item_nothing_to_wait_for(project, tracker):
    tracker.can_depend = False
    first = tracker.add(1, "first")
    tracker.add(2, "second").blockers = [first]                   # whatever a read carried
    sync.sync_project(project)
    assert store.get_item("demo", "2")["deps"] == [] and store.get_item("demo", "2")["deps_info"] == {}
    assert _started() == ["1", "2"]


def _label_calls(tracker, monkeypatch):
    """Every label the factory adds to or removes from an issue from here on, as (call, issue id, label)."""
    calls = []
    for name in ("add_label", "remove_label"):
        def recorded(issue_id, label, name=name, real=getattr(tracker, name)):
            calls.append((name, str(issue_id), label))
            return real(issue_id, label)
        monkeypatch.setattr(tracker, name, recorded)
    return calls


def _finish(item_id):
    """The agent working on the item is done with it and its work has landed."""
    item = store.get_item("demo", item_id)
    store.update_locked("demo", item_id, item["lock_owner"], item["fence"], status=store.DONE, release=True)
    store.release_slot("demo", item["slot"], item["lock_owner"])


def test_a_queued_issue_held_by_a_dependency_is_labelled_once_until_it_starts(project, tracker, monkeypatch):
    tracker.add(1, "first")
    tracker.add(2, "needs first")
    tracker.add(3, "third")
    tracker.block(2, by=1)
    sync.sync_project(project)
    assert _started() == ["1", "3"]
    assert board.BLOCKED in tracker.issues["2"].labels
    assert all(board.BLOCKED not in tracker.issues[i].labels for i in "13")     # nothing to wait for, no label
    assert store.get_item("demo", "2")[board.BLOCKED_MARK] is True and board.BLOCKED_MARK not in store.get_item("demo", "1")
    assert tracker.log.count(("label", "2", board.BLOCKED)) == 1

    # Nothing changed: the item remembers the label is there, and the tracker is not called for it.
    calls, logged = _label_calls(tracker, monkeypatch), list(tracker.log)
    assert _started() == [] and _started() == []
    assert tracker.log == logged and calls == []
    assert store.get_item("demo", "2")["status"] == store.READY

    _finish("1")
    assert _started() == ["2"]
    labels = tracker.issues["2"].labels
    assert board.IN_PROGRESS in labels and board.BLOCKED not in labels
    assert not store.get_item("demo", "2").get(board.BLOCKED_MARK)
    assert ("add_label", "2", board.BLOCKED) not in calls


def test_the_blocked_label_comes_off_when_the_dependency_is_done_and_no_agent_is_free(project, tracker, monkeypatch):
    store.update_project("demo", max_agents=1)
    for n in (1, 2, 3, 4):
        tracker.add(n, f"issue {n}")
    tracker.block(2, by=1)
    tracker.block(4, by=1)
    sync.sync_project(project)
    assert _started() == ["1"]                                    # 3 finds the only slot taken
    assert all(board.BLOCKED in tracker.issues[i].labels for i in "24")   # 4 too, queued behind the item that found it taken
    assert board.BLOCKED not in tracker.issues["3"].labels        # held by the agent limit, not by a dependency

    # 1 opens its pull request and frees the slot: 3 takes it, and 2 and 4 still wait for the merge.
    one = store.get_item("demo", "1")
    store.update_locked("demo", "1", one["lock_owner"], one["fence"], status=store.IN_REVIEW, release=True)
    store.release_slot("demo", one["slot"], one["lock_owner"])
    assert _started() == ["3"]
    assert all(board.BLOCKED in tracker.issues[i].labels for i in "24")

    # It merges while 3 still has the slot: nothing 2 and 4 wait for is left, but no agent is free.
    assert store.update_unlocked("demo", "1", (store.IN_REVIEW,), status=store.DONE)
    assert _started() == []
    for item_id in "24":
        item = store.get_item("demo", item_id)
        assert item["status"] == store.READY and board.BLOCKED_MARK not in item
        assert board.BLOCKED not in tracker.issues[item_id].labels
    calls = _label_calls(tracker, monkeypatch)
    assert _started() == [] and calls == []                       # and that is remembered too

    _finish("3")
    assert _started() == ["2"] and board.IN_PROGRESS in tracker.issues["2"].labels


def test_cancelling_a_waiting_item_removes_the_blocked_label_and_queueing_it_again_shows_it_again(project, tracker):
    tracker.add(1, "first")
    tracker.add(2, "needs first")
    tracker.block(2, by=1)
    sync.sync_project(project)
    assert _started() == ["1"] and board.BLOCKED in tracker.issues["2"].labels

    assert sync.cancel(project, "2", "moved back to the backlog")
    assert board.BLOCKED not in tracker.issues["2"].labels and "factory" not in tracker.issues["2"].labels
    assert board.BLOCKED_MARK not in store.get_item("demo", "2")

    assert sync.requeue(project, "2", "handed to the agents again")
    assert _started() == [] and board.BLOCKED in tracker.issues["2"].labels


def test_a_waiting_item_that_is_given_up_on_swaps_the_blocked_label_and_shows_it_again_on_a_retry(project, tracker):
    from factory.config import project_setting
    tracker.add(1, "first")
    tracker.add(2, "needs first")
    tracker.block(2, by=1)
    sync.sync_project(project)
    assert _started() == ["1"] and board.BLOCKED in tracker.issues["2"].labels

    store.update_unlocked("demo", "2", (store.READY,), attempts=project_setting(project, "max_attempts"))
    assert _started() == []
    two, labels = store.get_item("demo", "2"), tracker.issues["2"].labels
    assert two["status"] == store.FAILED and board.BLOCKED_MARK not in two
    assert board.FAILED in labels and board.BLOCKED not in labels

    assert sync.requeue(project, "2", "retry requested")
    assert _started() == [] and board.BLOCKED in tracker.issues["2"].labels


def test_a_tracker_that_refuses_the_blocked_label_does_not_stop_the_dispatcher(project, tracker, monkeypatch):
    tracker.add(1, "needs third")
    tracker.add(2, "second")
    tracker.add(3, "third")
    tracker.block(1, by=3)
    sync.sync_project(project)
    add_label, down = tracker.add_label, [True]

    def refusing(issue_id, label):
        if down[0] and label == board.BLOCKED:
            raise RuntimeError("tracker down")
        return add_label(issue_id, label)

    monkeypatch.setattr(tracker, "add_label", refusing)
    assert _started() == ["2", "3"]                               # the items queued after the one that waits still start
    one = store.get_item("demo", "1")
    assert one["status"] == store.READY and board.BLOCKED_MARK not in one       # nothing is remembered that isn't there
    assert board.BLOCKED not in tracker.issues["1"].labels

    down[0] = False                                               # the next tick tries again
    assert _started() == [] and board.BLOCKED in tracker.issues["1"].labels
    assert store.get_item("demo", "1")[board.BLOCKED_MARK] is True


def test_a_sandbox_that_fails_to_start_leaves_no_blocked_label_on_the_item_it_puts_back(project, tracker):
    tracker.add(1, "first")
    tracker.add(2, "needs first")
    tracker.block(2, by=1)
    sync.sync_project(project)
    assert _started() == ["1"] and board.BLOCKED in tracker.issues["2"].labels
    _finish("1")
    assert dispatch.dispatch(_projects(), start=Sandboxes(fail=True)) == 0
    two = store.get_item("demo", "2")
    assert two["status"] == store.READY and board.BLOCKED_MARK not in two
    assert board.BLOCKED not in tracker.issues["2"].labels


def test_a_sandbox_that_fails_to_start_puts_the_item_back(project, tracker):
    tracker.add(1)
    sync.sync_project(project)
    assert dispatch.dispatch(_projects(), start=Sandboxes(fail=True)) == 0
    item = store.get_item("demo", "1")
    assert item["status"] == store.READY and "lock_owner" not in item and "no capacity" in item["error"]
    assert store.busy_slots("demo") == 0
    assert dispatch.dispatch(_projects(), start=Sandboxes()) == 1  # and it can be picked up again


def test_stopping_a_working_agent_frees_its_slot_at_once(project, tracker):
    tracker.add(1)
    sync.sync_project(project)
    assert dispatch.dispatch(_projects(), start=Sandboxes()) == 1
    assert store.busy_slots("demo") == 1

    assert sync.stop(project, "1", "stopped")["was"] == "working"
    assert store.get_item("demo", "1")["status"] == store.CANCELLED
    assert store.busy_slots("demo") == 0                          # no waiting for the lease to run out


def test_stopping_the_only_agent_lets_the_next_queued_item_start(project, tracker):
    store.update_project("demo", max_agents=1)
    tracker.add(1, "first")
    tracker.add(2, "second")
    sync.sync_project(project)
    sandboxes = Sandboxes()
    assert dispatch.dispatch(_projects(), start=sandboxes) == 1
    assert [p["item"]["item_id"] for p in sandboxes.started] == ["1"]
    assert dispatch.dispatch(_projects(), start=sandboxes) == 0   # the one slot is busy

    assert sync.stop(project, "1", "stopped")["was"] == "working"
    assert dispatch.dispatch(_projects(), start=sandboxes) == 1
    assert [p["item"]["item_id"] for p in sandboxes.started] == ["1", "2"]
    assert store.get_item("demo", "2")["status"] == store.CLAIMED and store.busy_slots("demo") == 1


def test_an_item_stopped_queued_again_and_stopped_again_leaves_no_slot_behind(project, tracker):
    tracker.add(1)
    sync.sync_project(project)
    sandboxes = Sandboxes()
    assert dispatch.dispatch(_projects(), start=sandboxes) == 1
    first = sync.stop(project, "1", "stopped")
    assert first["was"] == "working" and store.busy_slots("demo") == 0

    assert sync.requeue(project, "1", "retry requested")
    assert dispatch.dispatch(_projects(), start=sandboxes) == 1
    again = store.get_item("demo", "1")
    assert again["lock_owner"] != first["session_id"]             # a new session, with the slot it took
    assert again["slot"] == sandboxes.started[-1]["lock"]["slot"] and store.busy_slots("demo") == 1

    second = sync.stop(project, "1", "stopped again")
    assert second == {"was": "working", "session_id": again["lock_owner"]}
    assert store.busy_slots("demo") == 0
    assert not [i for i in store.list_items("demo") if i["status"] in store.ACTIVE]


def test_a_slot_number_left_from_an_earlier_attempt_never_frees_another_agents_slot(project, tracker):
    tracker.add(1)
    sync.sync_project(project)
    sandboxes = Sandboxes()
    assert dispatch.dispatch(_projects(), start=sandboxes) == 1
    first = store.get_item("demo", "1")
    assert first["slot"] == 0

    # That attempt fails and gives its slot back; the number stays on the item. It is then
    # claimed without a slot, as items claimed before slots were recorded were.
    store.update_locked("demo", "1", first["lock_owner"], first["fence"], status=store.READY, release=True)
    store.release_slot("demo", 0, first["lock_owner"])
    assert store.claim_item("demo", "1", "an-older-dispatcher")
    assert store.get_item("demo", "1")["slot"] == 0

    # Another agent starts on another item and takes slot 0.
    tracker.add(2)
    sync.sync_project(project)
    assert dispatch.dispatch(_projects(), start=sandboxes) == 1
    other = sandboxes.started[-1]
    assert other["item"]["item_id"] == "2" and other["lock"]["slot"] == 0

    assert sync.stop(project, "1", "stopped")["was"] == "working"
    assert store.busy_slots("demo") == 1                          # the other agent's slot is still counted...
    assert store.renew_slot("demo", 0, other["lock"]["owner"])    # ...and still its own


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


def test_the_monthly_budget_counts_cached_tokens_once(project, tracker):
    """A month's input tokens are all input, cached or not. The cache counts say how much of it was cached:
    they are not more tokens."""
    sandboxes = Sandboxes()
    store.update_project("demo", monthly_token_budget=20_000)
    tracker.add(1)
    sync.sync_project(project)
    store.add_usage("demo", 14928, 4, cache_read_tokens=14887, cache_write_tokens=37)      # 14,932 tokens, not 29,856
    assert dispatch.dispatch(_projects(), start=sandboxes) == 1

    tracker.add(2)
    sync.sync_project(project)
    store.add_usage("demo", 5064, 4, cache_read_tokens=5000)                               # nearly all read from the cache: 20,000 now
    assert dispatch.dispatch(_projects(), start=sandboxes) == 0                            # they count toward the budget all the same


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
    assert api.body.endswith("\nPart of #50") and api.labels == [board.PROPOSED]
    # The dependency is a link in the tracker and no line of the description, set before the label that leads to the agents goes on.
    assert 'depends on' not in api.body.lower()
    assert tracker.links[final["api"]] == [final["db"]]
    assert tracker.log == [("create", final["db"]), ("create", final["api"]), ("link", final["api"], final["db"]),
                           ("label", final["api"], board.PROPOSED)]

    # Proposed tasks don't run until approved; approval releases them in dependency order.
    sync.sync_project(project)
    store.update_unlocked("demo", "50", (store.READY,), status=store.PLANNED, plan_issues=final)
    assert store.get_item("demo", final["api"]) is None
    sync.process_event(project, {"kind": "command", "command": "approve", "number": 50, "is_pr": False, "user": "dana"})
    assert store.get_item("demo", final["api"])["deps"] == [final["db"]]
    sandboxes = Sandboxes()
    dispatch.dispatch({p["id"]: p for p in store.list_projects()}, start=sandboxes)
    assert [p["item"]["item_id"] for p in sandboxes.started] == [final["db"]]


@pytest.mark.parametrize("auto", [False, True])
def test_sub_tasks_are_filed_with_the_labels_the_planner_is_given_beside_the_one_that_hands_them_over(project, tracker, auto):
    store.update_project("demo", auto_approve_plans=auto)
    project = store.get_project("demo")
    hand_over = "factory" if auto else board.PROPOSED
    plan = [
        {"key": "api", "title": "Add endpoint", "description": "d", "acceptance_criteria": ["returns 200"], "depends_on": ["db"]},
        {"key": "db", "title": "Add table", "description": "d", "acceptance_criteria": ["migration runs"]},
    ]
    tracker.add(50, "PRD", labels=["factory", "prd", "base:try-x"])
    calls, create = [], tracker.create_issue

    def create_issue(title, body, labels, parent_id=None):
        calls.append((title, list(labels)))
        return create(title, body, labels, parent_id=parent_id)

    tracker.create_issue = create_issue
    created = {}
    assert planner.create_issues(project, "50", plan[1:], tracker, created, lambda done: None, labels=["base:try-x"]) == []
    db = created["db"]
    # A retry files what is left with the label, and leaves the issue an earlier attempt filed as it is.
    tracker.issues[db].labels.remove("base:try-x")
    assert planner.create_issues(project, "50", plan, tracker, created, lambda done: None, labels=["base:try-x"]) == []
    api = created["api"]
    # The one with no dependency is created with both labels; the one with a dependency with the ordinary label, the other after its link.
    assert calls == [("Add table", [hand_over, "base:try-x"]), ("Add endpoint", ["base:try-x"])]
    assert tracker.log == [("create", db), ("create", api), ("link", api, db), ("label", api, hand_over)]
    assert tracker.issues[db].labels == [hand_over] and tracker.issues[api].labels == ["base:try-x", hand_over]

    # Without the argument a sub-task carries the hand-over label and nothing else, as it always did.
    plain = {}
    assert planner.create_issues(project, "50", plan, tracker, plain, lambda done: None) == []
    assert [tracker.issues[plain[key]].labels for key in ("db", "api")] == [[hand_over], [hand_over]]
    assert calls[2:] == [("Add table", [hand_over]), ("Add endpoint", [])]


PLAN = [
    {"key": "api", "title": "Add endpoint", "description": "d", "acceptance_criteria": ["returns 200"], "depends_on": ["db"]},
    {"key": "db", "title": "Add table", "description": "d", "acceptance_criteria": ["migration runs"]},
    {"key": "ui", "title": "Add page", "description": "d", "acceptance_criteria": ["it renders"], "depends_on": ["api", "db"]},
]


def test_planned_sub_tasks_never_carry_the_trigger_label_before_their_links_exist(project, tracker, monkeypatch):
    store.update_project("demo", auto_approve_plans=True)
    tracker.add(50, "PRD", labels=["factory", "prd"])
    calls, create = [], tracker.create_issue

    def create_issue(title, body, labels, parent_id=None):
        calls.append({"title": title, "labels": list(labels), "parent_id": parent_id})
        return create(title, body, labels, parent_id=parent_id)

    monkeypatch.setattr(tracker, "create_issue", create_issue)
    created, saves = {}, []
    assert planner.create_issues(store.get_project("demo"), "50", PLAN, tracker, created, lambda done: saves.append((dict(done), list(tracker.log)))) == []
    db, api, ui = created["db"], created["api"], created["ui"]
    assert tracker.log == [("create", db),
                           ("create", api), ("link", api, db), ("label", api, "factory"),
                           ("create", ui), ("link", ui, api), ("link", ui, db), ("label", ui, "factory")]
    # Only the task that waits for nothing is created with the label; the others get it after their last link.
    assert calls == [{"title": "Add table", "labels": ["factory"], "parent_id": "50"},
                     {"title": "Add endpoint", "labels": [], "parent_id": "50"},
                     {"title": "Add page", "labels": [], "parent_id": "50"}]
    assert tracker.links == {api: [db], ui: [api, db]}
    assert all(tracker.issues[i].labels == ["factory"] and "Part of #50" in tracker.issues[i].body for i in (db, api, ui))
    # Each issue is saved only once it has been linked and labelled: a retry never finds one half-done.
    assert [(sorted(done), log[-1]) for done, log in saves] == [
        (["db"], ("create", db)), (["api", "db"], ("label", api, "factory")), (["api", "db", "ui"], ("label", ui, "factory"))]
    comment = planner.summary_comment(store.get_project("demo"), PLAN, created, tracker)
    assert "Agents will pick these up in dependency order." in comment and "Not handed over" not in comment


@pytest.mark.parametrize("auto", [False, True])
def test_a_sub_task_missing_a_link_is_filed_without_a_label_and_is_not_released(project, tracker, auto):
    store.update_project("demo", auto_approve_plans=auto)
    project = store.get_project("demo")
    tracker.add(50, "PRD", labels=["factory", "prd"])
    tracker.link_errors["101"] = "the token may not link issues"       # #101 will be the db task
    created, told, saves = {}, [], []
    held = planner.create_issues(project, "50", PLAN, tracker, created, lambda done: saves.append(len(told)), on_held=told.append)
    assert created == {"db": "101", "api": "102", "ui": "103"}
    assert held == told and saves == [0, 1, 2]              # the caller hears of each before the save that records its issue
    assert [(f.issue.id, f.linked, f.failed) for f in held] == [
        ("102", [], {"101": "the token may not link issues"}), ("103", ["102"], {"101": "the token may not link issues"})]
    assert tracker.issues["102"].labels == [] and tracker.issues["103"].labels == []      # neither the trigger label nor the proposed one
    assert tracker.issues["101"].labels == ["factory" if auto else board.PROPOSED]
    assert not any(entry[0] == "label" for entry in tracker.log) and tracker.links == {"103": ["102"]}
    assert all("Part of #50" in tracker.issues[i].body for i in created.values())

    why = {f.issue.id: planner.why_held(f, tracker) for f in held}
    assert why == {"102": "not linked to #101 (the token may not link issues)", "103": "not linked to #101 (the token may not link issues)"}
    comment = planner.summary_comment(project, PLAN, created, tracker, why)
    assert "- #102: not linked to #101 (the token may not link issues)" in comment and "- #103: not linked to #101" in comment
    assert ("Agents will pick the others up" if auto else "The others are labelled `factory:proposed`") in comment
    assert "add the `factory` label there" in comment

    # Releasing the plan leaves them alone: nothing in the tracker would hold them back.
    sync.sync_project(project)
    store.update_unlocked("demo", "50", (store.READY,), status=store.PLANNED, plan_issues=created, plan_unlinked=why)
    before = list(tracker.log)
    result = sync.release_plan(project, store.get_item("demo", "50"))
    assert result["released"] == ["101"] and set(result["failed"]) == {"102", "103"}
    assert result["failed"]["102"].startswith("not linked to #101 (the token may not link issues); link it in the tracker")
    assert "add the 'factory' label there" in result["failed"]["102"]
    assert tracker.issues["102"].labels == [] and tracker.issues["103"].labels == []
    assert [entry for entry in tracker.log[len(before):] if entry[1] in ("102", "103")] == []
    assert store.get_item("demo", "102") is None and store.get_item("demo", "103") is None
    failure = [e["message"] for e in store.list_events("demo", "50") if e["kind"] == "release_failed"]
    assert len(failure) == 1 and "#102 (not linked to #101" in failure[0] and "#103" in failure[0]
    assert sync.release_plan(project, store.get_item("demo", "50"), ["103"])["released"] == []


def test_a_linked_sub_task_whose_label_is_refused_is_reported_and_can_still_be_released(project, tracker, monkeypatch):
    tracker.add(50, "PRD", labels=["factory", "prd"])
    label = tracker.add_label

    def add_label(issue_id, name):
        if name == board.PROPOSED:
            raise PermissionError("the token may not label issues")
        label(issue_id, name)

    monkeypatch.setattr(tracker, "add_label", add_label)
    created = {}
    held = planner.create_issues(project, "50", PLAN[:2], tracker, created, lambda done: None)
    assert [(f.issue.id, f.linked, f.failed, f.refused) for f in held] == [
        ("102", ["101"], {}, "PermissionError: the token may not label issues")]
    assert tracker.issues["102"].labels == [] and tracker.links == {"102": ["101"]}
    why = planner.why_held(held[0], tracker)
    assert why == "the tracker refused its label (PermissionError: the token may not label issues)"
    assert f"- #102: {why}" in planner.summary_comment(project, PLAN[:2], created, tracker, {"102": why})

    # Its links are set, so it is not one of `plan_unlinked` and approving the plan starts it like any other.
    sync.sync_project(project)
    store.update_unlocked("demo", "50", (store.READY,), status=store.PLANNED, plan_issues=created)
    assert sync.release_plan(project, store.get_item("demo", "50")) == {"released": ["101", "102"], "failed": {}}
    assert tracker.issues["102"].labels == ["factory"]


def test_a_released_sub_task_whose_links_cannot_be_read_is_not_queued_and_is_reported(project, tracker, monkeypatch):
    tracker.add(50, "PRD", labels=["factory", "prd"])
    created = {}
    assert planner.create_issues(project, "50", PLAN[:2], tracker, created, lambda done: None) == []
    sync.sync_project(project)
    store.update_unlocked("demo", "50", (store.READY,), status=store.PLANNED, plan_issues=created)
    read = tracker.blocked_by
    monkeypatch.setattr(tracker, "blocked_by", lambda issue: read(issue) if issue.id == "101" else (_ for _ in ()).throw(TimeoutError("timed out")))

    result = sync.release_plan(project, store.get_item("demo", "50"))
    assert result["released"] == ["101"] and list(result["failed"]) == ["102"]
    assert result["failed"]["102"] == ("its dependency links couldn't be read (timed out); it has the 'factory' label, "
                                       "and the next sync queues it once they can be read")
    assert store.get_item("demo", "102") is None and tracker.issues["102"].labels == ["factory"]

    monkeypatch.setattr(tracker, "blocked_by", read)
    assert sync.sync_project(project)["new"] == 1
    assert store.get_item("demo", "102")["deps"] == ["101"]       # queued knowing what it waits for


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


def test_auto_merge_merges_a_finished_pull_request_so_the_work_that_depends_on_it_starts(project, tracker, monkeypatch):
    from factory import http
    prs = {5: {"mergeable": None, "head": "h5"}}
    ci = {"runs": [], "statuses": []}
    merged, refuse = [], set()

    class Host:
        def call(self, method, path, body=None):
            if path.startswith("/commits/"):
                return ({"check_runs": ci["runs"]} if "check-runs" in path else {"state": "pending", "statuses": ci["statuses"]}), {}
            number = int(path.split("/")[2])
            pr = prs[number]
            if method == "PUT":
                if number in refuse:
                    raise http.HttpError(405, '{"message": "Squash merges are not allowed on this repository"}', "u")
                merged.append((number, body["merge_method"]))
                pr["merged"] = True
                return {}, {}
            return {"state": "closed" if pr.get("merged") else "open", "merged": bool(pr.get("merged")), "mergeable": pr["mergeable"],
                    "head": {"sha": pr["head"]}, "base": {"sha": "b1", "ref": "main"}}, {}

    monkeypatch.setattr(sync, "code_host", lambda p: Host())
    sandboxes = Sandboxes()
    monkeypatch.setattr(dispatch, "start_agent", sandboxes)

    def in_review(item_id, number, **attrs):
        claimed = store.claim_item("demo", item_id, f"s{item_id}")
        store.update_locked("demo", item_id, f"s{item_id}", claimed["fence"], status=store.IN_REVIEW, release=True,
                            pr_number=number, branch=f"factory/{item_id}", rework=None, **attrs)
        store.link_pr("demo", number, item_id)

    tracker.add(1, "first")
    tracker.add(2, "second")
    tracker.block(2, by=1)
    sync.sync_project(project)
    in_review("1", 5)
    prs[5]["mergeable"] = True

    # Off, which is the default: a finished pull request waits for a person.
    assert sync.auto_merge(project)["queued"] == [] and "automerge" not in store.get_item("demo", "1")

    store.update_project("demo", auto_merge=True)
    project = store.get_project("demo")
    for state in (None, False):                                   # GitHub hasn't worked it out; it conflicts
        prs[5]["mergeable"] = state
        assert sync.auto_merge(project)["queued"] == []
    prs[5]["mergeable"] = True
    ci["runs"] = [{"status": "in_progress", "conclusion": None}]  # the repository's CI is still running...
    assert sync.auto_merge(project)["queued"] == []
    ci["runs"] = [{"status": "completed", "conclusion": "failure"}]   # ...or failed
    assert sync.auto_merge(project)["queued"] == []
    ci["runs"], ci["statuses"] = [{"status": "completed", "conclusion": "success"}], [{"state": "pending"}]
    assert sync.auto_merge(project)["queued"] == [] and "automerge" not in store.get_item("demo", "1")

    # Clean and green: the next tick merges it and starts the item that was waiting on it.
    ci["statuses"] = [{"state": "success"}]
    store.update_project("demo", last_synced=0)
    result = dispatch.tick()
    assert merged == [(5, "squash")] and store.get_item("demo", "1")["status"] == store.DONE
    assert result["started"] == 1 and [p["item"]["item_id"] for p in sandboxes.started] == ["2"]
    assert any("merges finished pull requests automatically" in e["message"] for e in store.list_events("demo", "1"))

    # A merge GitHub refuses leaves the queue, and isn't queued again until an agent pushes to the branch.
    project = store.get_project("demo")
    tracker.add(3, "third")
    sync.sync_project(project)
    in_review("3", 7)
    prs[7] = {"mergeable": True, "head": "h7"}
    refuse.add(7)
    assert sync.auto_merge(project)["queued"] == ["3"] and sync.merge_queue(project)["stopped"] == ["3"]
    assert sync.auto_merge(project)["queued"] == [] and "automerge" not in store.get_item("demo", "3")
    refuse.clear()
    prs[7]["head"] = "h7b"
    ci["runs"] = [{"status": "queued", "conclusion": None}]
    assert sync.auto_merge(project)["queued"] == []                          # the new commit's CI hasn't finished
    ci["runs"] = []
    assert sync.auto_merge(project)["queued"] == ["3"] and sync.merge_queue(project)["merged"] == ["3"]

    # An agent pushed to a queued pull request (a rework): it isn't merged ahead of the new commit's CI.
    tracker.add(4, "fourth")
    sync.sync_project(project)
    in_review("4", 8)
    prs[8] = {"mergeable": True, "head": "h8"}
    assert sync.auto_merge(project)["queued"] == ["4"]
    prs[8]["head"], ci["runs"] = "h8b", [{"status": "in_progress", "conclusion": None}]
    assert sync.merge_queue(project)["waiting"] == ["4"]
    ci["runs"] = [{"status": "completed", "conclusion": "skipped"}]
    assert sync.merge_queue(project)["merged"] == ["4"]

    # With pull requests in other repositories to merge alongside, it is left for a person.
    tracker.add(6, "sixth")
    sync.sync_project(project)
    in_review("6", 9, linked_prs=[{"repo": "acme/api", "number": 3}])
    prs[9] = {"mergeable": True, "head": "h9"}
    assert sync.auto_merge(project)["queued"] == [] and "automerge" not in store.get_item("demo", "6")


def test_a_pull_request_event_merges_at_once_and_is_looked_at_again_when_it_is_too_early_to_tell(project, tracker, monkeypatch):
    prs = {5: {"mergeable": None, "head": "h5"}}
    merged = []

    class Host:
        def call(self, method, path, body=None):
            if path.startswith("/commits/"):
                return ({"check_runs": []} if "check-runs" in path else {"state": "pending", "statuses": []}), {}
            pr = prs[int(path.split("/")[2])]
            if method == "PUT":
                merged.append(int(path.split("/")[2]))
                pr["merged"] = True
                return {}, {}
            return {"state": "closed" if pr.get("merged") else "open", "merged": bool(pr.get("merged")), "mergeable": pr["mergeable"],
                    "head": {"sha": pr["head"]}, "base": {"sha": "b1", "ref": "main"}}, {}

    monkeypatch.setattr(sync, "code_host", lambda p: Host())
    tracker.add(1, "first")
    sync.sync_project(project)
    claimed = store.claim_item("demo", "1", "s1")
    store.link_pr("demo", 5, "1")
    event = {"kind": "pr_ready", "pr_numbers": [5]}

    # Off: nothing to do, and nothing to come back for.
    assert sync.process_event(project, event) is None
    store.update_project("demo", auto_merge=True)
    project = store.get_project("demo")

    # A pull request the factory didn't open is none of its business.
    assert sync.process_event(project, {"kind": "pr_ready", "pr_numbers": [99]}) is None

    # The agent has pushed but hasn't handed the item over yet: look again shortly.
    assert sync.process_event(project, event) == {**event, "attempt": 1}
    store.update_locked("demo", "1", "s1", claimed["fence"], status=store.IN_REVIEW, release=True, pr_number=5, branch="factory/1")

    # GitHub hasn't worked out whether it merges: look again, but only so many times.
    assert sync.process_event(project, {**event, "attempt": 1}) == {**event, "attempt": 2}
    assert sync.process_event(project, {**event, "attempt": sync.PR_READY_RETRIES}) is None
    assert merged == [] and "automerge" not in store.get_item("demo", "1")

    # Now it knows: merged on the spot, with nothing left to come back for.
    prs[5]["mergeable"] = True
    assert sync.process_event(project, {**event, "attempt": 2}) is None
    assert merged == [5] and store.get_item("demo", "1")["status"] == store.DONE

    # A conflicted one is not "too early": the conflict check deals with it.
    tracker.add(2, "second")
    sync.sync_project(project)
    claimed = store.claim_item("demo", "2", "s2")
    store.update_locked("demo", "2", "s2", claimed["fence"], status=store.IN_REVIEW, release=True, pr_number=6, branch="factory/2")
    store.link_pr("demo", 6, "2")
    prs[6] = {"mergeable": False, "head": "h6"}
    assert sync.process_event(project, {"kind": "pr_ready", "pr_numbers": [6]}) is None and merged == [5]


def test_a_planned_prd_is_done_once_every_sub_task_is(project, tracker):
    def plan(prd, subs):
        tracker.add(prd, "PRD", labels=("factory", "prd"))
        sync.sync_project(project)
        for n in subs:
            tracker.add(n, f"Sub-task {n}", labels=("factory:proposed",))
        store.update_unlocked("demo", str(prd), (store.READY,), status=store.PLANNED, plan_issues={f"k{n}": str(n) for n in subs})
        tracker.add_label(str(prd), board.PLANNED)
        return store.get_item("demo", str(prd))

    def in_review(item_id, number):
        claimed = store.claim_item("demo", item_id, f"s{item_id}")
        store.update_locked("demo", item_id, f"s{item_id}", claimed["fence"], status=store.IN_REVIEW, release=True, pr_number=number, branch="b")
        store.link_pr("demo", number, item_id)

    prd = plan(1, (10, 11, 12))
    sync.approve_plan(project, prd, ["10", "11"])                 # 12 stays proposed
    in_review("10", 50)
    in_review("11", 51)

    # One sub-task merged: the plan isn't finished.
    sync.process_event(project, {"kind": "pr_closed", "pr_number": 50, "merged": True})
    assert store.get_item("demo", "10")["status"] == store.DONE and store.get_item("demo", "1")["status"] == store.PLANNED
    # Both released ones merged, but one was never released and its issue is still open.
    sync.process_event(project, {"kind": "pr_closed", "pr_number": 51, "merged": True})
    assert sync.sync_project(project)["done"] == 0 and store.get_item("demo", "1")["status"] == store.PLANNED

    # Someone closes the unreleased one (not doing it after all): now everything planned is finished.
    tracker.issues["12"].open = False
    assert sync.sync_project(project)["done"] == 1
    done = store.get_item("demo", "1")
    assert done["status"] == store.DONE and done["issue_closed"] is True
    assert ("1", "completed") in tracker.closed and board.PLANNED not in tracker.issues["1"].labels
    assert ("1", "Closed: every sub-task planned from this is finished (#10, #11, #12).") in tracker.comments
    assert "all 3 sub-tasks are finished" in [e["message"] for e in store.list_events("demo", "1")]
    assert sync.sync_project(project)["done"] == 0                # and only once

    # The merge of the last sub-task finishes the plan there and then, without waiting for a sync.
    prd = plan(2, (20, 21))
    sync.approve_plan(project, prd)
    in_review("20", 60)
    in_review("21", 61)
    sync.process_event(project, {"kind": "pr_closed", "pr_number": 60, "merged": True})
    assert store.get_item("demo", "2")["status"] == store.PLANNED
    sync.process_event(project, {"kind": "pr_closed", "pr_number": 61, "merged": True})
    assert store.get_item("demo", "2")["status"] == store.DONE and ("2", "completed") in tracker.closed

    # A sub-task taken back to the backlog (its label removed) leaves the plan open...
    prd = plan(3, (30, 31))
    sync.approve_plan(project, prd)
    in_review("30", 70)
    sync.process_event(project, {"kind": "pr_closed", "pr_number": 70, "merged": True})
    tracker.remove_label("31", "factory")
    sync.sync_project(project)
    assert store.get_item("demo", "31")["status"] == store.CANCELLED and store.get_item("demo", "3")["status"] == store.PLANNED
    # ...until a person closes the PRD's issue themselves, which finishes it whatever became of its sub-tasks.
    tracker.issues["3"].open = False
    assert sync.sync_project(project)["done"] == 1
    assert store.get_item("demo", "3")["status"] == store.DONE
    assert "issue closed in the tracker" in [e["message"] for e in store.list_events("demo", "3")]


def _working(item_id, session="s1"):
    claimed = store.claim_item("demo", item_id, session)
    store.update_locked("demo", item_id, session, claimed["fence"], status=store.RUNNING, session_id=session)
    return claimed


def test_a_stopped_item_is_not_queued_again_by_a_sync_that_runs_before_its_label_is_gone(project, tracker, monkeypatch):
    sandboxes = Sandboxes()
    monkeypatch.setattr(dispatch, "start_agent", sandboxes)
    tracker.add(1, "Plan me", labels=["factory", "prd", board.IN_PROGRESS])
    sync.sync_project(project)
    _working("1")

    # Taking the first label off sends a webhook, and the sync it starts runs while the stop is
    # still under way. That sync used to see "cancelled, but labelled" and start a second agent.
    remove, during = tracker.remove_label, []

    def remove_label(issue_id, label):
        if not during:
            during.append(dispatch.tick(do_sync=False) and None)
            during.append(sync.sync_project(project))
            during.append(dispatch.tick(do_sync=False))
        remove(issue_id, label)

    monkeypatch.setattr(tracker, "remove_label", remove_label)
    assert sync.stop(project, "1", "stopped from the desktop app")["was"] == "working"
    assert during[1]["requeued"] == 0 and sandboxes.started == []
    item = store.get_item("demo", "1")
    assert item["status"] == store.CANCELLED and item["unlabelling"] == sync.UNLABEL_REMOVED
    assert tracker.issues["1"].labels == ["prd"]                  # the trigger label and the state label are gone
    assert [e["message"] for e in store.list_events("demo", "1") if e["kind"] == "queued"] == ["picked up from the tracker: Plan me"]

    # The next sync sees the label gone and stops keeping track of it.
    assert sync.sync_project(project)["requeued"] == 0 and "unlabelling" not in store.get_item("demo", "1")
    # From then on a label on the issue is someone asking for it, as it always was.
    tracker.add_label("1", "factory")
    assert sync.sync_project(project)["requeued"] == 1 and store.get_item("demo", "1")["status"] == store.READY


def test_a_label_the_tracker_will_not_remove_never_restarts_a_stopped_item(project, tracker, monkeypatch):
    sandboxes = Sandboxes()
    monkeypatch.setattr(dispatch, "start_agent", sandboxes)
    tracker.add(1)
    sync.sync_project(project)
    _working("1")
    remove, broken = tracker.remove_label, [True]

    def remove_label(issue_id, label):
        if broken[0]:
            raise RuntimeError("403 Resource not accessible")
        remove(issue_id, label)

    monkeypatch.setattr(tracker, "remove_label", remove_label)
    sync.stop(project, "1", "stopped from the desktop app")
    item = store.get_item("demo", "1")
    assert (item["status"], item["unlabelling"], item["unlabel_error"]) == (store.CANCELLED, sync.UNLABEL_PENDING, "403 Resource not accessible")
    assert "factory" in tracker.issues["1"].labels

    # Sync after sync, it stays stopped, and the failure is in its history once.
    for _ in range(3):
        store.update_project("demo", last_synced=0)
        assert dispatch.tick()["started"] == 0
    assert store.get_item("demo", "1")["status"] == store.CANCELLED and sandboxes.started == []
    assert [e["kind"] for e in store.list_events("demo", "1")].count("unlabel_failed") == 1

    # The tracker comes round: the next sync finishes the removal.
    broken[0] = False
    sync.sync_project(project)
    item = store.get_item("demo", "1")
    assert "factory" not in tracker.issues["1"].labels and item["unlabelling"] == sync.UNLABEL_REMOVED and "unlabel_error" not in item
    assert store.get_item("demo", "1")["status"] == store.CANCELLED

    # Asking for it again (the app's Retry, `/factory retry`) is a new decision: it is queued, with nothing left over.
    assert sync.requeue(project, "1", "retry requested")
    item = store.get_item("demo", "1")
    assert item["status"] == store.READY and "unlabelling" not in item and "factory" in tracker.issues["1"].labels


def test_a_listing_that_lags_is_told_apart_from_a_label_someone_put_back(project, tracker, monkeypatch):
    from factory.trackers.base import Issue
    tracker.add(1)
    tracker.add(2)
    sync.sync_project(project)
    assert sync.cancel(project, "1", "moved back to the backlog") and sync.cancel(project, "2", "moved back to the backlog")
    assert store.get_item("demo", "1")["unlabelling"] == sync.UNLABEL_REMOVED and tracker.issues["1"].labels == []

    # The tracker's list of labelled issues is behind: it still shows #1 with the label it no longer has.
    stale = Issue("1", "Do a thing", "", "https://t/1", ["factory"], True, None)
    listing = tracker.list_issues
    monkeypatch.setattr(tracker, "list_issues", lambda label: [stale])
    assert sync.sync_project(project)["requeued"] == 0 and store.get_item("demo", "1")["status"] == store.CANCELLED
    assert store.get_item("demo", "1")["unlabelling"] == sync.UNLABEL_REMOVED      # still watching: the label hasn't been seen gone

    # Someone puts the label back on #2 before any sync has seen it gone: that is a request, and it is honoured.
    monkeypatch.setattr(tracker, "list_issues", listing)
    tracker.add_label("2", "factory")
    counts = sync.sync_project(project)
    assert counts["requeued"] == 1 and store.get_item("demo", "2")["status"] == store.READY
    assert "unlabelling" not in store.get_item("demo", "2") and "unlabelling" not in store.get_item("demo", "1")


def test_releasing_a_plan_does_not_depend_on_the_trackers_list_of_labelled_issues(project, tracker, monkeypatch):
    """GitHub's list of labelled issues lags behind a label being added. A release that looked there
    for what it had just labelled found nothing, queued nothing, and still said it had released it."""
    tracker.add(1, "PRD", labels=("factory", "prd"))
    sync.sync_project(project)
    for n in (10, 11, 12):
        tracker.add(n, f"Sub-task {n}", labels=("factory:proposed",))
    store.update_unlocked("demo", "1", (store.READY,), status=store.PLANNED, plan_issues={"a": "10", "b": "11", "c": "12"})
    prd = store.get_item("demo", "1")
    monkeypatch.setattr(tracker, "list_issues", lambda label: [])            # the list hasn't caught up

    assert sync.release_plan(project, prd, ["10"]) == {"released": ["10"], "failed": {}}
    assert store.get_item("demo", "10")["status"] == store.READY and store.get_item("demo", "11") is None
    assert [e["message"] for e in store.list_events("demo", "1") if e["kind"] == "approved"] == ["1 of 3 sub-tasks released to agents"]

    # A label the tracker refuses is asked for once more, out loud; a sub-task is only released when it is really labelled.
    quiet = tracker.add_label
    refused = []

    def add_label(issue_id, label):
        if str(issue_id) == "11" and label == "factory":
            refused.append(issue_id)
            raise RuntimeError("502 from the tracker")
        quiet(issue_id, label)

    monkeypatch.setattr(tracker, "add_label", add_label)
    tracker.issues["12"].open = False
    result = sync.release_plan(project, prd, ["11", "12"])
    assert result["released"] == [] and len(refused) == 2
    assert "502 from the tracker" in result["failed"]["11"] and result["failed"]["12"] == "the issue is closed"
    assert store.get_item("demo", "11") is None and store.get_item("demo", "12") is None
    failure = [e["message"] for e in store.list_events("demo", "1") if e["kind"] == "release_failed"]
    assert len(failure) == 1 and "#11" in failure[0] and "#12" in failure[0]
    assert len([e for e in store.list_events("demo", "1") if e["kind"] == "approved"]) == 1     # nothing new was released


DEPS_KEY, DEPS_SHA = "0123456789abcdef" * 2 + "01234567", "fedcba9876543210" * 4


def _recorded_cache(**changed):
    return {"key": DEPS_KEY, "sha256": DEPS_SHA, "bytes": 52_428_800, "at": "2025-01-01T00:00:00Z"} | changed


@pytest.fixture
def bucket(table, monkeypatch):
    import boto3

    from factory import config
    s3 = boto3.client("s3", region_name=config.REGION)
    s3.create_bucket(Bucket="artifacts", CreateBucketConfiguration={"LocationConstraint": config.REGION})
    monkeypatch.setattr(config, "BUCKET_NAME", "artifacts")
    return s3


def _deps_cache(item=None):
    item = {"item_id": "1", "kind": "task", "lock_owner": "session-1", "fence": 1} | (item or {})
    return dispatch.agent_payload(store.get_project("demo"), item, 0)["deps_cache"]


def test_the_agent_is_handed_a_short_lived_link_to_its_projects_dependency_cache(project, bucket):
    from urllib.parse import parse_qs, unquote, urlparse

    assert _deps_cache() is None                                   # nothing recorded yet: no link
    store.update_project("demo", deps_cache=_recorded_cache())
    link = _deps_cache()
    assert set(link) == {"key", "sha256", "bytes", "url"}
    assert (link["key"], link["sha256"], link["bytes"]) == (DEPS_KEY, DEPS_SHA, 52_428_800)
    url = urlparse(link["url"])
    path = unquote(url.path)
    assert "X-Amz-Signature" in link["url"] and "artifacts" in url.netloc + path
    assert path[path.index("deps/"):] == f"deps/demo/{DEPS_KEY}/{DEPS_SHA}.tgz"
    bucket.put_object(Bucket="artifacts", Key=f"deps/demo/{DEPS_KEY}/{DEPS_SHA}.tgz", Body=b"archive")
    assert bucket.get_object(Bucket="artifacts", Key=path[path.index("deps/"):])["Body"].read() == b"archive"
    assert dispatch.DEPS_LINK_SECONDS == 900 and parse_qs(url.query)["X-Amz-Expires"] == ["900"]
    # The stored record still travels with the project, as it did.
    assert dispatch.agent_payload(store.get_project("demo"), {"item_id": "1", "lock_owner": "s", "fence": 1}, 0)["project"]["deps_cache"]["key"] == DEPS_KEY

    assert _deps_cache({"kind": "prd"}) is None                    # a planning run installs nothing
    store.update_project("demo", cache_dependencies=False)
    assert _deps_cache() is None                                   # the setting is off


def test_no_dependency_cache_link_without_a_bucket(project, bucket, monkeypatch):
    from factory import config
    store.update_project("demo", deps_cache=_recorded_cache())
    assert _deps_cache()["url"]
    monkeypatch.setattr(config, "BUCKET_NAME", "")
    assert _deps_cache() is None


@pytest.mark.parametrize("changed", [
    {"key": "../other/" + DEPS_KEY[:31]},                          # 40 characters, but a path into another project's cache
    {"key": DEPS_KEY[:38] + ".."},
    {"key": "other/" + DEPS_KEY},
    {"key": DEPS_KEY.upper()},
    {"key": DEPS_KEY[:39]},
    {"key": DEPS_KEY + "\n"},
    {"key": None},
    {"sha256": DEPS_SHA[:62] + ".."},
    {"sha256": DEPS_SHA[:32] + "/" + DEPS_SHA[:31]},
    {"sha256": "../../" + DEPS_SHA},
    {"sha256": DEPS_SHA + "0"},
    {"sha256": 12},
])
def test_a_recorded_cache_that_is_not_plain_hex_is_never_signed(project, bucket, monkeypatch, changed):
    import boto3
    signed = []
    client = boto3.client
    monkeypatch.setattr(boto3, "client", lambda *a, **k: signed.append(a) or client(*a, **k))
    store.update_project("demo", deps_cache=_recorded_cache(**changed))
    signed.clear()
    assert _deps_cache() is None and signed == []
    store.update_project("demo", deps_cache="deps/other/archive.tgz")     # a path where the record belongs
    signed.clear()
    assert _deps_cache() is None and signed == []


def test_a_dependency_cache_link_that_cannot_be_signed_does_not_stop_the_dispatch(project, tracker, bucket, monkeypatch, capsys):
    import boto3
    store.update_project("demo", deps_cache=_recorded_cache())
    client = boto3.client

    def no_s3(service, *args, **kwargs):
        if service == "s3":
            raise RuntimeError("no credentials")
        return client(service, *args, **kwargs)

    monkeypatch.setattr(boto3, "client", no_s3)
    payload = dispatch.agent_payload(store.get_project("demo"), {"item_id": "1", "kind": "task", "lock_owner": "s", "fence": 1}, 0)
    assert payload["deps_cache"] is None and payload["action"] == "factory_run" and payload["lock"]["slot"] == 0
    assert "could not link the dependency cache for demo: no credentials" in capsys.readouterr().out

    tracker.add(1, "first")
    sync.sync_project(store.get_project("demo"))
    sandboxes = Sandboxes()
    assert dispatch.dispatch(_projects(), start=sandboxes) == 1
    assert [p["deps_cache"] for p in sandboxes.started] == [None]
