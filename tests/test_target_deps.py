"""A blocker is done for a dependent only when its merged work is on the branch the dependent targets."""

import sys
from urllib.parse import parse_qs, unquote

from factory import board, dispatch, store, sync


class Sandboxes:
    """Stands in for AgentCore: records which sessions were started."""

    def __init__(self):
        self.started = []

    def __call__(self, session_id, payload):
        self.started.append(payload)


class Host:
    """GitHub, as far as the dispatcher asks it where a merged pull request's work is."""

    def __init__(self, monkeypatch):
        self.calls = []        # (method, path) of every call made
        self.pulls = {}        # number -> the pull request
        self.ahead = {}        # (branch, sha) -> how many commits of sha the branch lacks
        self.closed = []       # closed pull requests: {"base": ..., "head": owner:branch, "merged_at": ...}
        self.error = None      # raised by every call while set
        monkeypatch.setattr(sync, "code_host", lambda project: self)

    def call(self, method, path, body=None):
        self.calls.append((method, path))
        if self.error:
            raise self.error
        assert method == "GET"
        if path.startswith("/compare/"):
            branch, sha = path[len("/compare/"):].split("...")
            return {"ahead_by": self.ahead[(unquote(branch), sha)]}, {}
        if path.startswith("/pulls?"):
            asked = {key: values[0] for key, values in parse_qs(path.partition("?")[2]).items()}
            assert asked["state"] == "closed"
            return [p for p in self.closed if (p["base"], p["head"]) == (asked["base"], asked["head"])], {}
        return self.pulls[int(path.split("/")[2])], {}

    def asked(self):
        """The calls made since this was last read."""
        calls, self.calls = self.calls, []
        return calls


def _projects():
    return {p["id"]: p for p in store.list_projects()}


def _started():
    """Run the dispatcher once; the ids of the items it started an agent for."""
    sandboxes = Sandboxes()
    dispatch.dispatch(_projects(), start=sandboxes)
    return [p["item"]["item_id"] for p in sandboxes.started]


def _merge(project, item_id, number):
    """The agent working on the item opens pull request `number`, and it is merged."""
    item = store.get_item("demo", item_id)
    store.update_locked("demo", item_id, item["lock_owner"], item["fence"], status=store.IN_REVIEW, release=True,
                        pr_number=number, branch=f"factory/{item_id}")
    store.release_slot("demo", item["slot"], item["lock_owner"])
    store.link_pr("demo", number, item_id)
    sync.process_event(project, {"kind": "pr_closed", "pr_number": number, "merged": True})
    merged = store.get_item("demo", item_id)
    assert merged["status"] == store.DONE and merged["merged"] is True


def _by_id():
    return {i["item_id"]: i for i in store.list_items("demo")}


MERGED_AT = "2024-05-01T10:00:00Z"


def _on_try_x(project, tracker, host, dependents=(2,)):
    """Issue 1 targets `try-x` and is merged there as pull request 11 (merge commit `abc`, which
    `main` does not have); the `dependents`, which target `main`, wait for it."""
    store.update_project("demo", max_agents=5)
    tracker.add(1, "first", labels=["factory", "base:try-x"])
    for n in dependents:
        tracker.add(n, f"needs first ({n})")
        tracker.block(n, by=1)
    sync.sync_project(project)
    assert _started() == ["1"]
    _merge(project, "1", 11)
    host.pulls[11] = {"merge_commit_sha": "abc", "merged_at": MERGED_AT, "base": {"ref": "try-x"}}
    host.ahead[("main", "abc")] = 1
    assert host.asked() == []


def test_items_on_the_same_branch_wait_for_each_other_as_before_and_github_is_not_asked(project, tracker, monkeypatch):
    host = Host(monkeypatch)
    tracker.add(1, "first", labels=["factory", "base:try-x"])
    tracker.add(2, "needs first", labels=["factory", "base:try-x"])
    tracker.block(2, by=1)
    sync.sync_project(project)
    assert _started() == ["1"]
    assert _started() == []                                       # 1 is being worked on
    assert board.BLOCKED in tracker.issues["2"].labels

    _merge(project, "1", 11)
    assert _started() == ["2"]
    assert host.asked() == []
    assert "landed_on" not in store.get_item("demo", "1")         # where it landed is its own target: nothing more to store


def test_an_item_waits_for_a_blocker_merged_into_another_branch_until_that_work_reaches_its_own(project, tracker, monkeypatch):
    host = Host(monkeypatch)
    _on_try_x(project, tracker, host, dependents=(2, 3))

    assert _started() == []
    # One blocker and one target: GitHub is asked once in a tick, however many items wait for the pair.
    assert host.asked() == [("GET", "/pulls/11"), ("GET", "/compare/main...abc"),
                            ("GET", "/pulls?state=closed&base=main&head=acme%3Atry-x&sort=updated&direction=desc&per_page=100")]
    by_id = _by_id()
    for item_id in "23":
        held = by_id[item_id]
        assert held["status"] == store.READY and held[board.BLOCKED_MARK] is True
        assert board.BLOCKED in tracker.issues[item_id].labels
        assert store.landed_elsewhere(held, by_id, "main") == {"1": "try-x"}
        assert store.unfinished_deps(held, by_id, "main") == ["1"]
    assert "landed_on" not in by_id["1"]

    # `try-x` is merged into `main` with a merge commit (or fast-forwarded): main now contains the blocker's merge commit.
    host.ahead[("main", "abc")] = 0
    assert _started() == ["2", "3"]
    assert host.asked() == [("GET", "/pulls/11"), ("GET", "/compare/main...abc")]
    assert store.get_item("demo", "1")["landed_on"] == ["main"]
    for item_id in "23":
        assert board.BLOCKED not in tracker.issues[item_id].labels and not store.get_item("demo", item_id).get(board.BLOCKED_MARK)

    # It is remembered on the blocker: a later tick, and whatever shows the board, has no need to ask.
    tracker.add(4, "needs first too")
    tracker.block(4, by=1)
    sync.sync_project(project)
    by_id = _by_id()
    assert store.unfinished_deps(by_id["4"], by_id, "main") == [] and store.landed_elsewhere(by_id["4"], by_id, "main") == {}
    assert _started() == ["4"]
    assert host.asked() == []
    assert store.get_item("demo", "1")["landed_on"] == ["main"]


def test_a_branch_promoted_by_a_squash_merge_counts_once_that_merge_is_later_than_the_blockers(project, tracker, monkeypatch):
    host = Host(monkeypatch)
    _on_try_x(project, tracker, host)
    host.closed += [
        {"base": "main", "head": "acme:try-x", "merged_at": "2024-04-30T09:00:00Z"},     # promoted before the blocker was merged
        {"base": "main", "head": "acme:try-x", "merged_at": None},                        # closed without merging
        {"base": "main", "head": "acme:try-y", "merged_at": "2024-05-02T09:00:00Z"},     # another branch
        {"base": "release", "head": "acme:try-x", "merged_at": "2024-05-02T09:00:00Z"},  # into another branch
    ]
    assert _started() == []
    assert "landed_on" not in store.get_item("demo", "1")

    host.closed.append({"base": "main", "head": "acme:try-x", "merged_at": "2024-05-02T09:00:00Z"})
    host.asked()
    assert _started() == ["2"]
    assert [path.partition("?")[0] for _, path in host.asked()] == ["/pulls/11", "/compare/main...abc", "/pulls"]
    assert store.get_item("demo", "1")["landed_on"] == ["main"]


def test_a_pull_request_that_was_merged_into_the_dependents_branch_after_all_needs_no_comparison(project, tracker, monkeypatch):
    host = Host(monkeypatch)
    _on_try_x(project, tracker, host)
    host.pulls[11]["base"]["ref"] = "main"                        # someone pointed the pull request at main before merging it
    assert _started() == ["2"]
    assert host.asked() == [("GET", "/pulls/11")]
    assert store.get_item("demo", "1")["landed_on"] == ["main"]


def test_a_branch_name_is_quoted_in_the_comparison(project, tracker, monkeypatch):
    host = Host(monkeypatch)
    store.update_project("demo", max_agents=5)
    tracker.add(1, "first")
    tracker.add(2, "needs first", labels=["factory", "base:release/2.0"])
    tracker.block(2, by=1)
    sync.sync_project(project)
    assert _started() == ["1"]
    _merge(project, "1", 11)
    host.pulls[11] = {"merge_commit_sha": "abc", "merged_at": MERGED_AT, "base": {"ref": "main"}}
    host.ahead[("release/2.0", "abc")] = 0

    by_id = _by_id()
    assert store.landed_elsewhere(by_id["2"], by_id, "main") == {"1": "main"}
    assert _started() == ["2"]
    assert host.asked() == [("GET", "/pulls/11"), ("GET", "/compare/release%2F2.0...abc")]
    assert store.get_item("demo", "1")["landed_on"] == ["release/2.0"]


def test_a_code_host_that_fails_keeps_the_dependent_waiting_and_the_rest_of_the_queue_moving(project, tracker, monkeypatch, capsys):
    from factory import http
    host = Host(monkeypatch)
    _on_try_x(project, tracker, host)
    tracker.add(3, "on its own")
    sync.sync_project(project)
    host.ahead[("main", "abc")] = 0
    host.error = http.HttpError(502, "bad gateway", "u")

    assert _started() == ["3"]
    assert "could not check dependency 1" in capsys.readouterr().out
    waiting = store.get_item("demo", "2")
    assert waiting["status"] == store.READY and waiting[board.BLOCKED_MARK] is True
    assert "landed_on" not in store.get_item("demo", "1")

    host.error = None                                             # GitHub answers again: the next tick finds the work in main
    assert _started() == ["2"]


def test_a_merged_blocker_whose_pull_request_is_unknown_keeps_the_dependent_waiting_without_a_call(project, tracker, monkeypatch, capsys):
    host = Host(monkeypatch)
    tracker.add(1, "first", labels=["factory", "base:try-x"])
    tracker.add(2, "needs first")
    tracker.block(2, by=1)
    sync.sync_project(project)
    assert store.update_unlocked("demo", "1", (store.READY,), status=store.DONE, merged=True)

    assert _started() == []
    assert host.asked() == [] and "could not check dependency 1" in capsys.readouterr().out
    assert board.BLOCKED in tracker.issues["2"].labels


def test_one_blocker_is_done_for_the_dependent_on_its_branch_and_not_for_the_one_on_another_in_the_same_tick(project, tracker, monkeypatch):
    host = Host(monkeypatch)
    _on_try_x(project, tracker, host)
    tracker.add(3, "needs first, on its branch", labels=["factory", "base:try-x"])
    tracker.block(3, by=1)
    sync.sync_project(project)

    assert _started() == ["3"]                                    # 2 is asked about first, and its answer is not 3's
    assert store.get_item("demo", "2")["status"] == store.READY
    by_id = _by_id()
    assert store.unfinished_deps(by_id["2"], by_id, "main") == ["1"] and store.unfinished_deps(by_id["3"], by_id, "main") == []


def test_a_blocker_that_was_not_merged_and_one_that_is_not_an_item_are_done_as_before_whatever_the_branches(project, tracker, monkeypatch):
    host = Host(monkeypatch)
    store.update_project("demo", max_agents=5)
    tracker.add(1, "closed by hand", labels=["factory", "base:try-x"])
    tracker.add(2, "needs the closed one")
    tracker.add(3, "nobody handed this over", labels=["base:try-x"])
    tracker.add(4, "needs the one that is no item")
    tracker.block(2, by=1)
    tracker.block(4, by=3)
    sync.sync_project(project)
    assert _started() == ["1"]

    one = store.get_item("demo", "1")
    store.update_locked("demo", "1", one["lock_owner"], one["fence"], status=store.IN_REVIEW, release=True, pr_number=11, branch="factory/1")
    store.release_slot("demo", one["slot"], one["lock_owner"])
    tracker.issues["1"].open = False                              # a person closes the issue; its pull request was never merged
    sync.sync_project(project)
    one = store.get_item("demo", "1")
    assert one["status"] == store.DONE and not one.get("merged") and one["target_branch"] == "try-x"
    by_id = _by_id()
    assert store.unfinished_deps(by_id["2"], by_id, "main") == [] and store.landed_elsewhere(by_id["2"], by_id, "main") == {}
    assert store.unfinished_deps(by_id["4"], by_id, "main") == ["3"] and store.landed_elsewhere(by_id["4"], by_id, "main") == {}
    assert _started() == ["2"]                                    # 4 waits for an issue that is still open

    tracker.issues["3"].open = False
    assert _started() == ["4"]
    assert host.asked() == []
    assert "landed_on" not in store.get_item("demo", "1")


def test_the_cli_lists_a_blocker_merged_into_another_branch_as_waited_on(project, tracker, monkeypatch, capsys):
    from cli import factory as factory_cli
    from cli import main as cli_main
    host = Host(monkeypatch)
    _on_try_x(project, tracker, host)
    monkeypatch.setattr(factory_cli, "_connect", lambda args: {})
    monkeypatch.setattr(sys, "argv", ["cloudagent", "factory", "items", "demo"])

    cli_main.main()
    assert "READY (waiting on 1)" in capsys.readouterr().out
    assert store.update_unlocked("demo", "1", (store.DONE,), landed_on=["main"])
    cli_main.main()
    assert "READY (waiting on" not in capsys.readouterr().out
