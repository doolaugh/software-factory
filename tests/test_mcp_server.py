"""The MCP server that lets Claude Code hand work to the factory."""

import json

from desktop import mcp_server


class Api:
    def __init__(self, projects=("demo",)):
        self.projects, self.calls = list(projects), []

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

    def factory_create_issue(self, project, title, body, prd, queue):
        self.calls.append(("create", project, title, body, prd, queue))
        return {"item_id": "8", "url": "https://github.com/acme/demo/issues/8"}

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
    assert not failed and "Filed issue 8 in demo and queued it" in text and "issues/8" in text
    text, failed = call(api, "create_issue", title="Tidy the logs", body="Less noise.", queue=False)
    assert not failed and "demo's backlog" in text and "No agent is working on it" in text
    text, failed = call(api, "tell_agent", item_id="7", instructions="Return JSON, not text.")
    assert not failed and "queued for an agent to rework" in text
    assert api.calls == [("create", "demo", "Add rate limiting", "Per IP.", True, True), ("create", "demo", "Tidy the logs", "Less noise.", False, False),
                         ("tell", "demo", "7", "Return JSON, not text.")]


def test_problems_come_back_as_tool_errors_the_model_can_read():
    text, failed = call(Api(), "get_item", item_id="99")
    assert failed and text == "There's no item '99' in 'demo'."
    text, failed = call(Api(("web", "api")), "list_items")
    assert failed and text == "Say which project: web, api"
    assert "| Add a health check |" in call(Api(("web", "api")), "list_items", project="api")[0]
    assert call(Api(), "delete_everything")[1] is True
