"""The `cloudagent factory` commands, against the mocked table."""

import sys

import pytest

from cli import factory as factory_cli
from cli import main as cli_main
from factory import store, sync


@pytest.fixture
def cli(project, tracker, monkeypatch, capsys):
    monkeypatch.setattr(factory_cli, "_connect", lambda args: {
        "WebhookUrl": "https://hooks.example/webhook/", "WebhookSecretId": "cloudagent/factory/webhook-secret"})

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["cloudagent", "factory", *argv])
        cli_main.main()
        return capsys.readouterr().out

    return run


def test_connecting_a_project_and_watching_it(cli, tracker):
    tracker.add(1, "Add login")
    tracker.add(2, "Add users table")
    tracker.block(1, by=2)
    out = cli("project", "add", "web", "--repo", "https://github.com/acme/web", "--max-agents", "4",
              "--check", "test=make test", "--setup", "make deps")
    assert "added project 'web'" in out and "2 open issue(s) labelled 'factory'" in out
    assert "Payload URL:   https://hooks.example/webhook/web" in out and "Events:        issues, issue_dependencies, issue_comment, " in out and "check_suite" in out
    web = store.get_project("web")
    assert web["max_agents"] == 4 and web["checks"] == [{"name": "test", "command": "make test"}] and web["setup"] == ["make deps"]

    sync.sync_project(web)
    store.claim_item("web", "2", "session-1")
    store.acquire_slot("web", 4, "session-1")
    status = cli("status")
    assert "factory: running" in status and "agents at work:" in status and "Add users table" in status
    row = next(line.split() for line in status.splitlines() if line.startswith("web "))
    assert row[:4] == ["web", "1/4", "1", "1"]                    # agents, ready, working
    assert "READY (waiting on 2)" in cli("items", "web")
    shown = cli("show", "web", "2")
    assert "locked by:" in shown and "picked up from the tracker" in shown

    # Every unfinished dependency is listed, whether or not the factory has an item for it.
    tracker.add(3, "Pick a session store", labels=[])             # an issue nobody handed to the agents
    tracker.add_outside("acme/other#9")                           # one in another repository
    tracker.block(1, by=3)
    tracker.block(1, by="acme/other#9")
    sync.sync_project(web)
    assert "READY (waiting on 2, 3, acme/other#9)" in cli("items", "web")
    shown = cli("show", "web", "1")
    assert 'waits for:    ["2", "3", "acme/other#9"]' in shown and 'depends on' not in shown
    tracker.issues["3"].open = False
    sync.sync_project(web)
    assert "READY (waiting on 2, acme/other#9)" in cli("items", "web")


def test_steering_commands(cli, tracker):
    tracker.add(5, "Checkout PRD")
    assert "queued as a PRD" in cli("plan", "demo", "5")
    assert store.get_item("demo", "5")["kind"] == "prd" and "prd" in tracker.issues["5"].labels

    assert "paused" in cli("pause", "demo") and store.get_project("demo")["paused"] is True
    assert "running" in cli("resume", "demo") and store.get_project("demo")["paused"] is False
    cli("pause")
    assert store.get_settings()["paused"] is True and "factory: PAUSED" in cli("status")
    cli("resume")

    with pytest.raises(SystemExit):
        cli("retry", "demo", "5")                                  # it's READY, not failed
    assert "cancelled 5" in cli("cancel", "demo", "5")
    assert "queued 5 again" in cli("retry", "demo", "5")
    assert store.get_item("demo", "5")["status"] == store.READY
    with pytest.raises(SystemExit):
        cli("show", "nope", "1")
