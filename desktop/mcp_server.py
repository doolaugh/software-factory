"""The factory as an MCP server, so Claude Code (or any MCP client) in your own
terminal can see the board, file issues and talk to the agents.

    claude mcp add --scope user software-factory -- /path/to/python -m desktop.mcp_server
    codex mcp add software-factory --env PYTHONPATH=/path/to/checkout -- /path/to/python -m desktop.mcp_server

It speaks MCP over stdio: one JSON-RPC message per line on stdin and stdout.
It uses the same AWS account, region and stack as the desktop app, read from
~/.cloudagent/config.json, and does everything through `FactoryApi`, so an
issue filed from here is exactly an issue filed from the app.

It only hands work to the factory. It has no tool that edits code: changes are
still made by the agents in their sandboxes, behind the checks and the reviewer.
"""

import json
import sys

from desktop import setup_api
from desktop.factory_api import FactoryApi
from factory import store

PROTOCOL_VERSION = "2025-06-18"
INSTRUCTIONS = (
    "AWS Software Factory runs AI agents that work a project's issues in cloud sandboxes and open pull requests. "
    "Use these tools to see what the agents are doing and to hand them work. To get code changed in a factory "
    "project, file an issue with create_issue or send instructions about an existing item with tell_agent, rather "
    "than editing it yourself. Both can start paid agent work, so confirm the wording with the person first, and ask whether a new issue should go to the agents now or only into the backlog. "
    "Write issues an agent can act on without this conversation: what should change, why, and how to tell it works."
)


class Factory(FactoryApi):
    """FactoryApi with the desktop app's saved settings."""

    def _config(self) -> dict:
        try:
            return json.loads(setup_api.CONFIG_FILE.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}


def _tool(name: str, description: str, properties: dict, required: tuple = (), read_only: bool = False) -> dict:
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": list(required)},
            "annotations": {"readOnlyHint": read_only, "destructiveHint": False, "openWorldHint": True}}


PROJECT = {"type": "string", "description": "The project's name. Optional when the factory has only one project."}
TOOLS = [
    _tool("list_projects", "The projects connected to the factory: name, repository, whether it is paused, and how "
                           "many items are in each state.", {}, read_only=True),
    _tool("list_items", "A project's board: every work item with its id, status, kind, title, branch and pull request.",
          {"project": PROJECT}, read_only=True),
    _tool("get_item", "One work item in full: description, status, error, pull request and recent history.",
          {"project": PROJECT, "item_id": {"type": "string"}}, ("item_id",), read_only=True),
    _tool("create_issue", "File an issue in the project's tracker. Show the person the title and body first, and ask "
                          "whether to hand it to the agents now (queue=true, which starts paid agent work right away) or "
                          "only add it to the backlog (queue=false), to hand over later from the app. Use kind \"prd\" "
                          "only for a feature that needs several pull requests. When the issue must wait for other "
                          "issues of the project, pass their ids (from list_items) in depends_on: they are set as dependency links in "
                          "the tracker, and no agent starts the issue until each is done. Do not write dependencies "
                          "into the body: a line there has no effect.",
          {"project": PROJECT, "title": {"type": "string", "description": "Short and imperative."},
           "body": {"type": "string", "description": "Markdown: what should change, why, and acceptance criteria."},
           "kind": {"type": "string", "enum": ["task", "prd"]},
           "queue": {"type": "boolean", "description": "true: hand it to the agents now. false: backlog only. The person's choice."},
           "depends_on": {"type": "array", "items": {"type": "string"},
                          "description": "Ids of the project's issues the new one must wait for, as list_items shows them. "
                                         "Leave it out when the issue waits for nothing."}},
          ("title", "body", "queue")),
    _tool("tell_agent", "Send instructions about an existing work item to its agent. In review or failed: an agent "
                        "reworks the same branch and updates the pull request. Working or queued: the agent gets it "
                        "as a note mid-run. This starts paid agent work: get the person's go-ahead first.",
          {"project": PROJECT, "item_id": {"type": "string"}, "instructions": {"type": "string"}}, ("item_id", "instructions")),
]


def _project(api, args: dict) -> str:
    """The project a call is about: the one named, or the only one there is."""
    name = str(args.get("project") or "").strip()
    if name:
        return name
    overview = api.factory_overview()
    if not overview.get("connected"):
        raise RuntimeError(overview.get("error") or "The factory isn't reachable.")
    names = [p["id"] for p in overview["projects"]]
    if len(names) == 1:
        return names[0]
    raise ValueError("Say which project: " + ", ".join(names) if names else "The factory has no projects yet. Connect one in the desktop app.")


def _depends_on(value) -> list[str]:
    """The issue ids a `create_issue` call names in `depends_on`. Raises with a message meant for the model."""
    if value is None:
        return []
    if not isinstance(value, list) or any(isinstance(v, bool) or not isinstance(v, (str, int)) or not str(v).strip() for v in value):
        raise ValueError("depends_on is a list of issue ids as list_items shows them, for example [\"12\", \"15\"]. "
                         "Leave it out when the issue waits for nothing.")
    return list(dict.fromkeys(str(v).strip() for v in value))


def _listed(ids) -> str:
    ids = [str(i) for i in ids]
    return ("issues " + ", ".join(ids[:-1]) + " and " + ids[-1]) if len(ids) > 1 else f"issue {ids[0]}"


def _filed(project: str, made: dict, queue: bool) -> str:
    """What `factory_create_issue` did, for the model to pass on: where the issue is, what it waits for,
    and, when a link or the hand-over failed, that no agent has it and why."""
    ident, link = made["item_id"], f" {made['url']}" if made.get("url") else ""
    linked, unlinked, refused = made.get("linked") or [], made.get("unlinked") or [], made.get("refused") or ""
    waits = f" It is linked in the tracker to wait for {_listed(linked)}" if linked else ""
    if unlinked:
        missing = "; ".join(f"issue {u['id']} ({u.get('reason') or 'no reason given'})" for u in unlinked)
        start = (f"Filed issue {ident} in {project}, but it was not handed to the agents: it" if queue
                 else f"Filed issue {ident} in {project}'s backlog, not handed to the agents, and it")
        return (f"{start} could not be linked in the tracker to wait for {missing}.{link}{waits + '.' if waits else ''} "
                "The issue is in the backlog and no agent starts it. Do not file it again: tell the person, who can set "
                "the missing link in the tracker and hand the issue over from the app.")
    if refused:
        return (f"Filed issue {ident} in {project}, but it was not handed to the agents: the tracker did not take the "
                f"label that hands it over ({refused}).{link}{waits + '.' if waits else ''} The issue is in the backlog and no "
                "agent starts it. Do not file it again: tell the person, who can hand it over from the app.")
    if queue:
        return (f"Filed issue {ident} in {project} and queued it for the agents.{link}"
                f"{waits + ': no agent starts it until each is done.' if waits else ''}")
    return (f"Filed issue {ident} in {project}'s backlog.{link}{waits + '.' if waits else ''} "
            "No agent is working on it until it is handed over from the app.")


def call_tool(api, name: str, args: dict) -> str:
    """Run one tool and return its result as text. Raises with a message meant for the model."""
    if name == "list_projects":
        overview = api.factory_overview()
        if not overview.get("connected"):
            raise RuntimeError(overview.get("error") or "The factory isn't reachable.")
        rows = [{"project": p["id"], "repository": p.get("repo_url"), "paused": bool(p.get("paused")),
                 "items": p.get("counts") or {}} for p in overview["projects"]]
        return json.dumps({"factory_paused": overview.get("paused", False), "projects": rows}, indent=1)
    project = _project(api, args)
    if name == "list_items":
        items = api.factory_board(project)["items"]
        if not items:
            return f"{project} has no work items yet."
        rows = [f"{i['item_id']} | {store.item_state(i)} | {i.get('kind')} | {i.get('title')}"
                f"{' | branch ' + i['branch'] if i.get('branch') else ''}{' | PR #' + str(i['pr_number']) if i.get('pr_number') else ''}"
                for i in items]
        return f"Project {project}\nid | status | kind | title | branch | pull request\n" + "\n".join(rows)
    if name == "get_item":
        item = api.factory_item(project, str(args.get("item_id", "")))
        history = [f"- {e.get('kind')}: {e.get('message')}" for e in item.get("events", [])[-15:]]
        # `state` says where it stands in words; the raw phase is only true while an agent holds the item.
        fields = {k: store.item_state(item) if k == "state" else item.get(k)
                  for k in ("item_id", "title", "kind", "status", "state", "phase", "attempts", "branch", "pr_number", "pr_url", "url", "error")
                  if k != "phase" or item.get("status") in store.ACTIVE}
        return json.dumps({k: v for k, v in fields.items() if v}, indent=1) + "\n\nDescription:\n" + (item.get("body") or "(none)") \
            + "\n\nRecent history:\n" + ("\n".join(history) or "(none)")
    if name == "create_issue":
        if not isinstance(args.get("queue"), bool):
            raise ValueError("Say queue=true to hand it to the agents now, or queue=false to only add it to the backlog. Ask the person which.")
        deps = _depends_on(args.get("depends_on"))
        made = api.factory_create_issue(project, str(args.get("title", "")), str(args.get("body", "")), args.get("kind") == "prd", args["queue"],
                                        depends_on=deps)
        return _filed(project, made, args["queue"])
    if name == "tell_agent":
        item_id = str(args.get("item_id", ""))
        how = api.factory_tell_agent(project, item_id, str(args.get("instructions", "")))["how"]
        return (f"The note is on its way to the agent working on item {item_id}." if how == "note"
                else f"Item {item_id} is queued for an agent to rework; its pull request is updated when the checks pass.")
    raise ValueError(f"There's no tool named '{name}'.")


def handle(api, message: dict) -> dict | None:
    """Answer one JSON-RPC message; None for notifications, which get no reply."""
    method, ident = message.get("method"), message.get("id")
    if ident is None:
        return None
    params = message.get("params") or {}

    def reply(result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": ident, "result": result}

    if method == "initialize":
        return reply({"protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION, "capabilities": {"tools": {}},
                      "serverInfo": {"name": "software-factory", "title": "AWS Software Factory", "version": "0.1.0"},
                      "instructions": INSTRUCTIONS})
    if method == "ping":
        return reply({})
    if method == "tools/list":
        return reply({"tools": TOOLS})
    if method == "tools/call":
        try:
            text, failed = call_tool(api, str(params.get("name", "")), params.get("arguments") or {}), False
        except Exception as exc:  # noqa: BLE001 - the model reads the reason and can act on it
            text, failed = (str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc)) or type(exc).__name__, True
        return reply({"content": [{"type": "text", "text": text}], "isError": failed})
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> None:
    out = sys.stdout
    sys.stdout = sys.stderr           # stdout carries the protocol; anything a library prints goes to stderr
    api = Factory()
    config = api._config()
    setup_api.apply_aws(config.get("profile", ""), config.get("region") or "us-west-2")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            answer = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            answer = handle(api, message) if isinstance(message, dict) else None
        if answer is not None:
            out.write(json.dumps(answer) + "\n")
            out.flush()


if __name__ == "__main__":
    main()
