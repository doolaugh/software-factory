"""The MCP server that lets Claude Code hand work to the factory."""

import json
import shlex
import subprocess
import sys

from desktop import mcp_server, setup_api
from desktop.factory_api import FactoryApi


class Api:
    def __init__(self, projects=("demo",)):
        self.projects, self.calls = list(projects), []
        self.unlinkable, self.refused = {}, ""     # issue id -> why the tracker won't link to it; why it won't take the trigger label

    def factory_overview(self):
        return {"connected": True, "paused": False,
                "projects": [{"id": p, "repo_url": f"https://github.com/acme/{p}", "paused": False, "counts": {"READY": 1}} for p in self.projects]}

    def factory_board(self, project):
        return {"items": [{"item_id": "7", "status": "IN_REVIEW", "phase": None, "kind": "task", "title": "Add a health check",
                           "branch": "factory/7-health", "pr_number": 9}]}

    def factory_item(self, project, item_id):
        if item_id != "7":
            raise KeyError(f"There's no item '{item_id}' in '{project}'.")
        return {"item_id": "7", "title": "Add a health check", "status": "IN_REVIEW", "body": "GET /health", "events": [{"kind": "pr", "message": "opened"}]}

    def factory_create_issue(self, project, title, body, prd, queue, depends_on=None):
        self.calls.append(("create", project, title, body, prd, queue, depends_on))
        failed = [d for d in depends_on or [] if d in self.unlinkable]
        linked = [d for d in depends_on or [] if d not in self.unlinkable]
        handed_over = queue and not failed and not (linked and self.refused)
        return {"item_id": "8", "url": "https://github.com/acme/demo/issues/8", "queued": handed_over, "linked": linked,
                "unlinked": [{"id": d, "reason": self.unlinkable[d]} for d in failed],
                "refused": self.refused if queue and linked and not failed else ""}

    def factory_tell_agent(self, project, item_id, text):
        self.calls.append(("tell", project, item_id, text))
        return {"how": "rework"}


def ask(api, method, ident=1, **params):
    return mcp_server.handle(api, {"jsonrpc": "2.0", "id": ident, "method": method, "params": params})


def call(api, name, **arguments):
    result = ask(api, "tools/call", name=name, arguments=arguments)["result"]
    return result["content"][0]["text"], result["isError"]


def test_it_speaks_the_protocol():
    api = Api()
    hello = ask(api, "initialize", protocolVersion="2025-03-26", capabilities={}, clientInfo={"name": "t", "version": "0"})["result"]
    assert hello["protocolVersion"] == "2025-03-26" and hello["capabilities"] == {"tools": {}} and hello["serverInfo"]["name"] == "software-factory"
    assert mcp_server.handle(api, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None      # notifications get no reply
    assert ask(api, "ping")["result"] == {}
    tools = ask(api, "tools/list")["result"]["tools"]
    assert [t["name"] for t in tools] == ["list_projects", "list_items", "get_item", "create_issue", "tell_agent"]
    assert all(t["inputSchema"]["type"] == "object" for t in tools)
    filing = tools[3]
    assert filing["inputSchema"]["properties"]["depends_on"]["type"] == "array" and "list_items" in filing["inputSchema"]["properties"]["depends_on"]["description"]
    assert filing["inputSchema"]["required"] == ["title", "body", "queue"]                  # an issue that waits for nothing names none
    assert "pass their ids (from list_items) in depends_on" in filing["description"] and "Do not write dependencies into the body" in filing["description"]
    assert [t["annotations"]["readOnlyHint"] for t in tools] == [True, True, True, False, False]
    assert ask(api, "resources/list")["error"]["code"] == -32601
    json.dumps(tools)                                                # everything it sends is plain JSON


def test_claude_code_can_read_the_board_and_hand_work_to_the_agents():
    api = Api()
    text, failed = call(api, "list_projects")
    assert not failed and json.loads(text)["projects"][0] == {"project": "demo", "repository": "https://github.com/acme/demo", "paused": False, "items": {"READY": 1}}
    text, failed = call(api, "list_items")                           # one project: no need to name it
    assert not failed and "7 | IN_REVIEW/pull request open | task | Add a health check | branch factory/7-health | PR #9" in text
    assert "GET /health" in call(api, "get_item", item_id="7")[0]

    text, failed = call(api, "create_issue", title="Add rate limiting", body="Per IP.", kind="prd")
    assert failed and "Ask the person which" in text and api.calls == []         # queue or backlog is the person's choice
    text, failed = call(api, "create_issue", title="Add rate limiting", body="Per IP.", kind="prd", queue=True)
    assert not failed and text == "Filed issue 8 in demo and queued it for the agents. https://github.com/acme/demo/issues/8"
    text, failed = call(api, "create_issue", title="Tidy the logs", body="Less noise.", queue=False)
    assert not failed and text == ("Filed issue 8 in demo's backlog. https://github.com/acme/demo/issues/8 "
                                   "No agent is working on it until it is handed over from the app.")
    text, failed = call(api, "tell_agent", item_id="7", instructions="Return JSON, not text.")
    assert not failed and "queued for an agent to rework" in text
    assert api.calls == [("create", "demo", "Add rate limiting", "Per IP.", True, True, []), ("create", "demo", "Tidy the logs", "Less noise.", False, False, []),
                         ("tell", "demo", "7", "Return JSON, not text.")]


def test_an_issue_is_filed_with_the_issues_it_waits_for():
    api = Api()
    text, failed = call(api, "create_issue", title="Document the limits", body="README.", queue=True, depends_on=["2", "3"])
    assert not failed and api.calls == [("create", "demo", "Document the limits", "README.", False, True, ["2", "3"])]
    assert text == ("Filed issue 8 in demo and queued it for the agents. https://github.com/acme/demo/issues/8 "
                    "It is linked in the tracker to wait for issues 2 and 3: no agent starts it until each is done.")
    text, failed = call(api, "create_issue", title="Document the limits", body="README.", queue=False, depends_on=[2, " 2 "])
    assert not failed and api.calls[-1][-2:] == (False, ["2"])                    # a number is an id too, and one named twice is one link
    assert "demo's backlog" in text and "It is linked in the tracker to wait for issue 2. No agent is working on it" in text

    for not_ids in ("2, 3", 2, {"id": "2"}, ["2", ""], [["2"]], [True], [{"id": "2"}]):
        text, failed = call(api, "create_issue", title="Document the limits", body="README.", queue=True, depends_on=not_ids)
        assert failed and text.startswith("depends_on is a list of issue ids as list_items shows them"), not_ids
    assert len(api.calls) == 2                                                    # nothing was filed for those
    text, failed = call(api, "create_issue", title="Document the limits", body="README.", depends_on=["2"])
    assert failed and "Ask the person which" in text and len(api.calls) == 2      # dependencies don't answer queue or backlog


def test_an_issue_whose_link_could_not_be_set_is_reported_as_filed_and_not_handed_over():
    api = Api()
    api.unlinkable = {"3": "issue 3 is not in this repository", "4": "the token may not set dependencies"}
    text, failed = call(api, "create_issue", title="Document the limits", body="README.", queue=True, depends_on=["2", "3", "4"])
    assert not failed                                   # the issue exists: an error would invite filing it a second time
    assert text.startswith("Filed issue 8 in demo, but it was not handed to the agents: it could not be linked in the tracker to wait for "
                           "issue 3 (issue 3 is not in this repository); issue 4 (the token may not set dependencies). "
                           "https://github.com/acme/demo/issues/8 It is linked in the tracker to wait for issue 2. ")
    assert "queued it" not in text and "no agent starts it" in text and "Do not file it again" in text

    text, failed = call(api, "create_issue", title="Document the limits", body="README.", queue=False, depends_on=["3"])
    assert not failed and text.startswith("Filed issue 8 in demo's backlog, not handed to the agents, and it could not be linked in the "
                                          "tracker to wait for issue 3 (issue 3 is not in this repository). ")
    assert "It is linked" not in text

    api.unlinkable, api.refused = {}, "HttpError: 403 Forbidden"              # every link set, then the trigger label is refused
    text, failed = call(api, "create_issue", title="Document the limits", body="README.", queue=True, depends_on=["2"])
    assert not failed and text.startswith("Filed issue 8 in demo, but it was not handed to the agents: the tracker did not take the "
                                          "label that hands it over (HttpError: 403 Forbidden). ")
    assert "It is linked in the tracker to wait for issue 2." in text and "queued it" not in text and "Do not file it again" in text


def test_problems_come_back_as_tool_errors_the_model_can_read():
    text, failed = call(Api(), "get_item", item_id="99")
    assert failed and text == "There's no item '99' in 'demo'."
    text, failed = call(Api(("web", "api")), "list_items")
    assert failed and text == "Say which project: web, api"
    assert "| Add a health check |" in call(Api(("web", "api")), "list_items", project="api")[0]
    assert call(Api(), "delete_everything")[1] is True


def test_the_settings_commands_register_this_server_with_this_installation_s_paths_quoted_for_a_shell(tmp_path, monkeypatch):
    python, checkout = tmp_path / "Software Factory" / ".venv" / "bin" / "python", tmp_path / "Software Factory's checkout"
    monkeypatch.setattr(sys, "executable", str(python))
    monkeypatch.setattr(setup_api, "PROJECT_ROOT", checkout)
    commands = FactoryApi().factory_mcp_command()
    server = [str(python), "-m", "desktop.mcp_server"]                # what a shell hands on, spaces and the quote included
    assert shlex.split(commands["command"]) == ["claude", "mcp", "add", "--scope", "user", "software-factory", "--", *server]
    assert shlex.split(commands["codex"]) == ["codex", "mcp", "add", "software-factory", "--env", f"PYTHONPATH={checkout}", "--", *server]
    assert "\n" not in commands["codex"]                              # one line to paste


def test_the_server_codex_is_given_starts_in_any_folder_with_only_what_the_command_names(tmp_path):
    words = shlex.split(FactoryApi().factory_mcp_command()["codex"])
    name, value = words[words.index("--env") + 1].split("=", 1)
    hello = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
    done = subprocess.run(words[words.index("--") + 1:], input=hello, capture_output=True, text=True, timeout=120,
                          cwd=tmp_path, env={name: value, "HOME": str(tmp_path)})   # no settings file there: it starts without one
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["result"]["serverInfo"]["name"] == "software-factory"
