"""An item's `phase` is its sandbox's progress marker, so it only means something while an agent
holds the item. Everything that prints an item as text (the chat's tools and item facts, the MCP
server, the CLI) describes it through store.item_state, and a status change made outside the
sandbox takes the phase the last agent left with it."""

import json
import sys
import types

import pytest

from cli import factory as factory_cli
from cli import main as cli_main
from desktop import mcp_server
from desktop.assistant_api import AssistantApi
from desktop.factory_api import FactoryApi
from factory import dispatch, store, sync

OUTPUTS = {"WebhookUrl": "https://hooks.example/webhook/", "WebhookSecretId": "cloudagent/factory/webhook-secret",
           "TableName": "factory-test", "DashboardUrl": "https://console.example/dash"}


class Desk(FactoryApi, AssistantApi):
    """The desktop app's factory API with the chat's tools on top, as desktop/app.py combines them."""


@pytest.fixture
def api(project, tracker, monkeypatch):
    monkeypatch.setattr(FactoryApi, "_factory", lambda self: OUTPUTS)
    return Desk()


def _work(tracker, item_id, title="Do a thing"):
    """Queue an issue and have an agent pick it up."""
    tracker.add(item_id, title)
    sync.sync_project(store.get_project("demo"))
    claimed = store.claim_item("demo", str(item_id), f"s{item_id}")
    store.update_locked("demo", str(item_id), f"s{item_id}", claimed["fence"], status=store.RUNNING, phase="coding")
    return claimed


def _publish(tracker, item_id, number):
    """The agent's last write when it opens a pull request (agent/factory_run.py)."""
    claimed = _work(tracker, item_id)
    assert store.update_locked("demo", str(item_id), f"s{item_id}", claimed["fence"], status=store.IN_REVIEW, release=True,
                               phase="in review", pr_number=number, pr_url=f"https://github.com/acme/demo/pull/{number}",
                               branch=f"factory/{item_id}-do-a-thing")
    store.link_pr("demo", number, str(item_id))


def _chat(item_id=""):
    return types.SimpleNamespace(project_id="demo", item_id=item_id)


def _row(text, item_id):
    return next(line for line in text.splitlines() if line.startswith(f"{item_id} | "))


def _detail(text):
    """The JSON a tool printed for one item, before its description."""
    return json.loads(text.partition("\n\nDescription:")[0])


def test_a_merged_item_reads_as_done_and_merged_everywhere(api, tracker, monkeypatch, capsys):
    _publish(tracker, 1, 7)
    assert store.get_item("demo", "1")["phase"] == "in review"
    sync.process_event(store.get_project("demo"), {"kind": "pr_closed", "pr_number": 7, "merged": True})
    merged = store.get_item("demo", "1")
    assert merged["status"] == store.DONE and merged["merged"] is True and "phase" not in merged

    # An item finished before the phase was cleaned up still carries what its agent left. It reads the same.
    _publish(tracker, 2, 8)
    store.update_unlocked("demo", "2", (store.IN_REVIEW,), status=store.DONE, merged=True, phase="in review")
    assert store.get_item("demo", "2")["phase"] == "in review"

    for item_id, number in (("1", 7), ("2", 8)):
        chat_list = api._tool_factory_items(_chat(), None, None, {}, {})
        chat_item = api._tool_factory_item(_chat(), None, None, {"item_id": item_id}, {})
        mcp_list = mcp_server.call_tool(api, "list_items", {})                  # one project: no need to name it
        mcp_item = mcp_server.call_tool(api, "get_item", {"project": "demo", "item_id": item_id})
        facts = api._assistant_item_context(_chat(item_id))

        for listed in (chat_list, mcp_list):
            assert _row(listed, item_id) == f"{item_id} | DONE/merged | task | Do a thing | branch factory/{item_id}-do-a-thing | PR #{number}"
        for shown in (chat_item, mcp_item):
            detail = _detail(shown)
            assert detail["status"] == "DONE" and detail["state"] == "DONE/merged" and "phase" not in detail
            assert detail["pr_number"] == number
        assert "Status: DONE/merged\n" in facts and "Phase" not in facts
        for text in (chat_list, chat_item, mcp_list, mcp_item, facts):
            assert "in review" not in text.lower().replace("_", " ")

    monkeypatch.setattr(factory_cli, "_connect", lambda args: OUTPUTS)
    monkeypatch.setattr(sys, "argv", ["cloudagent", "factory", "show", "demo", "2"])
    cli_main.main()
    shown = capsys.readouterr().out
    assert "status:       DONE/merged\n" in shown and "phase:" not in shown and "in review" not in shown


def test_a_working_item_still_shows_its_phase(api, tracker, monkeypatch, capsys):
    _work(tracker, 1)
    chat_list = api._tool_factory_items(_chat(), None, None, {}, {})
    mcp_list = mcp_server.call_tool(api, "list_items", {"project": "demo"})
    assert _row(chat_list, "1") == _row(mcp_list, "1") == "1 | RUNNING/coding | task | Do a thing"
    for shown in (api._tool_factory_item(_chat(), None, None, {"item_id": "1"}, {}),
                  mcp_server.call_tool(api, "get_item", {"project": "demo", "item_id": "1"})):
        detail = _detail(shown)
        assert (detail["status"], detail["state"], detail["phase"]) == ("RUNNING", "RUNNING/coding", "coding")
    assert "Status: RUNNING/coding\n" in api._assistant_item_context(_chat("1"))

    tracker.add(2, "Just picked up")
    sync.sync_project(store.get_project("demo"))
    store.claim_item("demo", "2", "s2")
    assert _row(api._tool_factory_items(_chat(), None, None, {}, {}), "2") == "2 | CLAIMED/starting | task | Just picked up"

    monkeypatch.setattr(factory_cli, "_connect", lambda args: OUTPUTS)
    monkeypatch.setattr(sys, "argv", ["cloudagent", "factory", "show", "demo", "1"])
    cli_main.main()
    assert "status:       RUNNING/coding\n" in capsys.readouterr().out


def test_an_item_in_review_says_whether_its_pull_request_is_open_or_waits_for_a_person(api, tracker, monkeypatch):
    _publish(tracker, 1, 7)
    claimed = _work(tracker, 2, "Gated thing")                              # a project with approve_before_pr: pushed, no pull request yet
    store.update_locked("demo", "2", "s2", claimed["fence"], status=store.IN_REVIEW, release=True, phase="awaiting approval",
                        branch="factory/2-gated", pending_pr={"title": "Gated thing", "body": "b", "base": "main"})
    waiting = "IN_REVIEW/waiting for a person to open the pull request"

    def everywhere(item_id):
        """What each reader says about the item's state."""
        said = [_row(api._tool_factory_items(_chat(), None, None, {}, {}), item_id).split(" | ")[1],
                _row(mcp_server.call_tool(api, "list_items", {"project": "demo"}), item_id).split(" | ")[1],
                _detail(api._tool_factory_item(_chat(), None, None, {"item_id": item_id}, {}))["state"],
                _detail(mcp_server.call_tool(api, "get_item", {"project": "demo", "item_id": item_id}))["state"]]
        facts = api._assistant_item_context(_chat(item_id))
        said.append(next(line for line in facts.splitlines() if line.startswith("Status: ")).removeprefix("Status: "))
        for shown in (api._tool_factory_item(_chat(), None, None, {"item_id": item_id}, {}),
                      mcp_server.call_tool(api, "get_item", {"project": "demo", "item_id": item_id})):
            assert "phase" not in _detail(shown)                   # the agent let go of it: its phase is not a fact any more
        return set(said)

    assert everywhere("1") == {"IN_REVIEW/pull request open"}
    assert everywhere("2") == {waiting}
    assert "Awaiting approval: " in api._assistant_item_context(_chat("2"))

    # The person approves: the pull request opens, and the phase open_pending_pr writes on purpose is kept.
    class Hub:
        def open_pull_request(self, title, body, branch, base):
            return {"html_url": "https://github.com/acme/demo/pull/9", "number": 9}

    monkeypatch.setattr(sync, "code_host", lambda project: Hub())
    sync.open_pending_pr(store.get_project("demo"), store.get_item("demo", "2"), "approved in the desktop app")
    opened = store.get_item("demo", "2")
    assert opened["status"] == store.IN_REVIEW and opened["phase"] == "in review" and opened["pr_number"] == 9
    assert everywhere("2") == {"IN_REVIEW/pull request open"}


def test_however_an_item_leaves_its_agent_no_phase_is_left_behind(api, tracker):
    project = store.get_project("demo")

    # Cancelled while in review, then queued again.
    _publish(tracker, 1, 7)
    assert sync.cancel(project, "1", "moved back to the backlog")
    cancelled = store.get_item("demo", "1")
    assert cancelled["status"] == store.CANCELLED and "phase" not in cancelled
    assert sync.requeue(project, "1", "queued again")
    assert store.get_item("demo", "1")["status"] == store.READY and "phase" not in store.get_item("demo", "1")

    # Stopped while an agent was working on it.
    _work(tracker, 2)
    assert sync.stop(project, "2", "stopped")["was"] == "working"
    stopped = store.get_item("demo", "2")
    assert stopped["status"] == store.CANCELLED and "phase" not in stopped

    # Failed, then queued again with Retry.
    claimed = _work(tracker, 3)
    store.update_locked("demo", "3", "s3", claimed["fence"], status=store.FAILED, release=True, phase="failed", error="the checks never passed")
    assert store.get_item("demo", "3")["phase"] == "failed"         # what the sandbox wrote, as it wrote it
    sync.process_event(project, {"kind": "command", "command": "retry", "number": 3, "is_pr": False, "user": "dana"})
    retried = store.get_item("demo", "3")
    assert retried["status"] == store.READY and "phase" not in retried

    # The agent's sandbox died and its lease ran out.
    tracker.add(4)
    sync.sync_project(project)
    store.claim_item("demo", "4", "s4", ttl=-5)
    assert store.get_item("demo", "4")["phase"] == "starting"
    assert dispatch.reap({"demo": project}) == 1
    reaped = store.get_item("demo", "4")
    assert reaped["status"] == store.READY and "phase" not in reaped

    # The issue was closed in the tracker.
    _publish(tracker, 5, 8)
    tracker.issues["5"].open = False
    sync.sync_project(project)
    closed = store.get_item("demo", "5")
    assert closed["status"] == store.DONE and "phase" not in closed

    states = {row.split(" | ")[0]: row.split(" | ")[1] for row in api._tool_factory_items(_chat(), None, None, {}, {}).splitlines()[1:]}
    assert states == {"1": "READY", "2": "CANCELLED", "3": "READY", "4": "READY", "5": "DONE/issue closed"}


def test_a_finished_prd_says_its_sub_tasks_finished(api, tracker):
    project = store.get_project("demo")
    tracker.add(1, "PRD", labels=("factory", "prd"))
    sync.sync_project(project)
    claimed = store.claim_item("demo", "1", "s1")
    tracker.add(10, "Sub-task", labels=("factory:proposed",))
    store.update_locked("demo", "1", "s1", claimed["fence"], status=store.PLANNED, release=True, phase="planned", plan_issues={"a": "10"})
    assert _row(mcp_server.call_tool(api, "list_items", {"project": "demo"}), "1") == "1 | PLANNED | prd | PRD"

    sync.approve_plan(project, store.get_item("demo", "1"), ["10"])
    sub = store.claim_item("demo", "10", "s10")
    store.update_locked("demo", "10", "s10", sub["fence"], status=store.IN_REVIEW, release=True, phase="in review", pr_number=50, branch="b")
    store.link_pr("demo", 50, "10")
    sync.process_event(project, {"kind": "pr_closed", "pr_number": 50, "merged": True})
    prd = store.get_item("demo", "1")
    assert prd["status"] == store.DONE and "phase" not in prd

    for listed in (api._tool_factory_items(_chat(), None, None, {}, {}), mcp_server.call_tool(api, "list_items", {"project": "demo"})):
        assert _row(listed, "1") == "1 | DONE/sub-tasks finished | prd | PRD"
        assert _row(listed, "10").startswith("10 | DONE/merged | task | Sub-task")
    detail = _detail(mcp_server.call_tool(api, "get_item", {"project": "demo", "item_id": "1"}))
    assert detail["state"] == "DONE/sub-tasks finished" and "phase" not in detail
