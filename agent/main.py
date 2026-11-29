"""AgentCore Runtime entrypoint.

BedrockAgentCoreApp wraps this in an HTTP server exposing POST /invocations
and GET /ping on :8080 (the contract AgentCore Runtime requires), parses the
JSON payload, and streams whatever this generator yields back to the caller
as newline-delimited JSON.

The `agent` object below is created once at import time, not per-invocation.
AgentCore Runtime keeps one warm process per session (each session = its own
microVM), and routes every invocation carrying the same runtimeSessionId to
that same process - so the module-level `agent` (and its conversation
history) and the on-disk repo checkout both persist naturally across a
task's follow-up messages, with no session bookkeeping needed on our side.

Streamed events (the client contract - Strands' internal event shapes never
leave the runtime, so upgrading Strands can't break clients):
    {"type": "status", "message": "..."}
    {"type": "error", "message": "..."}
    {"type": "text", "text": "..."}            streamed assistant text delta
    {"type": "tool_call", "name": "...", "input": {...}}
    {"type": "tool_result", "status": "success"|"error", "output": "..."}
    {"type": "diff", "branch": ..., "base": ..., "commits": [...], "stat": ...,
     "diff": ..., "truncated": bool, "untracked": [...]}
    {"type": "done", "input_tokens": N, "output_tokens": N, "cache_read_tokens": N, "cache_write_tokens": N,
     "branch": "..."}                          input_tokens is all input; the cache counts are the part of it
                                               read from and written to the prompt cache
    {"type": "exec_start", "id": "...", "command": "...", "timeout": N}
    {"type": "exec_output", "id": "...", "stream": "stdout"|"stderr"|"system", "text": "..."}
    {"type": "exec_exit", "id": "...", "code": N, "duration": S, "timed_out": bool,
     "killed": bool, "truncated": bool}
    {"type": "preview", "source": "agent"|"user", "image": "<base64>", "format": "jpeg",
     "url": ..., "path": ..., "title": ..., "status": N, "viewport": ..., "width": N,
     "height": N, "full_page": bool, "console_errors": [...], "failed_requests": [...], "ts": T}
    {"type": "heartbeat"}                      sent after 15s without other events, so
                                               clients can use a short read timeout
    {"type": "preview_status", "running": bool, "ready": bool, "command": ..., "port": N,
     "url": ..., "started": T, "exit_code": N|null, "log": "...", "suggestion": {...},
     "error": "..." (only when starting failed)}
Clients should ignore unknown types so new ones can be added compatibly.

Expected payload shapes:
    {"prompt": "...", "repo_url": "https://github.com/org/repo", "base_branch": "main"}
        `repo_url`/`base_branch` are only needed (and only used) on the first
        message of a session; follow-ups just need `prompt`.
    {"action": "diff"}
        Return the working branch's changes directly - no model call.
    {"action": "open_pr", "prompt": "optional extra instructions"}
        The only way the agent is allowed to open a pull request.
    {"action": "exec", "command": "...", "timeout": 600}
        Run a command in the repo checkout and stream its output - no model call.
    {"action": "exec_kill", "id": "..."}
        Stop a running command (and its child processes).
    {"action": "preview_status"}
    {"action": "preview_start", "command": "npm run dev", "port": 5173, "timeout": 180}
    {"action": "preview_stop"}
    {"action": "preview", "path": "/", "viewport": "desktop"|"tablet"|"phone", "full_page": false}
        Run the repo's web app in the background and screenshot it (see preview.py).
        No model call; the agent has its own tools for the same thing.
    {"action": "factory_run", "project": {...}, "item": {...}, "lock": {"owner", "fence", "slot"}}
        Sent by the factory dispatcher to a fresh session. Replies with
        {"type": "accepted", ...} and then works the item unattended in the
        background (see factory_run.py); progress goes to the factory's
        DynamoDB table, not to this stream.
"""

import asyncio
import os
import threading

from bedrock_agentcore.runtime import BedrockAgentCoreApp

from factory import store

from . import factory_run, preview, terminal, workspace
from .coding_agent import build_agent
from .coding_agent import stream as model_stream
from .events import client_events as _client_events
from .events import new_usage as _new_usage
from .events import preview_event as _preview_event
from .tools import github
from .workspace import ensure_repo

app = BedrockAgentCoreApp()
# Each session is a fresh sandbox, so this reads the model saved in the factory's settings as it starts.
agent = build_agent(store.default_model())

_repo_ready = False
_agent_busy = False  # a model turn is in progress; user commands wait for it

# A tool can run for minutes without producing an event (the first Chromium
# launch, npm install, a slow test suite). Without traffic the client can't
# tell that apart from a dead connection, so send a heartbeat when it's quiet.
HEARTBEAT_SECONDS = 15


async def _with_heartbeat(events):
    """Re-yield `events`, adding a heartbeat after HEARTBEAT_SECONDS of silence."""
    queue: asyncio.Queue = asyncio.Queue()
    done = object()

    async def pump():
        try:
            async for event in events:
                await queue.put(event)
        except Exception as exc:  # noqa: BLE001 - handed to the consumer below
            await queue.put(exc)
        finally:
            await queue.put(done)

    task = asyncio.create_task(pump())
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SECONDS)
            except asyncio.TimeoutError:
                yield {"type": "heartbeat"}
                continue
            if item is done:
                return
            if isinstance(item, Exception):
                raise item
            yield item
    finally:
        # Also reached when the client disconnects: stop the underlying stream too.
        task.cancel()


async def _preview_action(action: str, payload: dict):
    if not _repo_ready:
        yield {"type": "error", "message": "this session has no repo checked out yet"}
        return
    try:
        if action == "preview_status":
            yield {"type": "preview_status", **preview.status()}
        elif action == "preview_stop":
            if _agent_busy:
                raise RuntimeError("the agent is working - stop the server when it finishes")
            await asyncio.to_thread(preview.stop)
            yield {"type": "preview_status", **preview.status()}
        elif action == "preview_start":
            command, port = payload.get("command"), payload.get("port")
            if _agent_busy:
                raise RuntimeError("the agent is working - start the server when it finishes")
            if not isinstance(command, str) or not command.strip() or not str(port or "").isdigit():
                raise ValueError("preview_start needs a 'command' and a numeric 'port'")
            status = await asyncio.to_thread(preview.start, command, int(port), int(payload.get("timeout") or 180))
            yield {"type": "preview_status", **status}
        else:  # "preview": screenshots are read-only, so they're fine while the agent works
            image, info = await asyncio.to_thread(
                preview.screenshot, str(payload.get("path") or "/"), str(payload.get("viewport") or "desktop"),
                bool(payload.get("full_page")),
            )
            yield _preview_event(image, info, "user")
    except Exception as exc:  # noqa: BLE001 - surface server/browser failures to the client
        yield {"type": "error", "message": str(exc)}


def _start_factory_run(payload: dict):
    """Accept an unattended factory task and work it in the background.

    The dispatcher only waits for "accepted". Registering an async task makes
    /ping report HealthyBusy, which keeps AgentCore from idling the session
    out while the agent works with no client connected.
    """
    project, item, lock = payload.get("project") or {}, payload.get("item") or {}, payload.get("lock") or {}
    if not project.get("id") or not project.get("repo_url") or not item.get("item_id") \
            or not lock.get("owner") or lock.get("fence") is None:
        yield {"type": "error", "message": "factory_run needs project (id, repo_url), item (item_id) and lock (owner, fence)"}
        return
    if factory_run.busy or _agent_busy or _repo_ready:
        yield {"type": "error", "message": "this sandbox is already in use; factory tasks need a fresh session"}
        return
    factory_run.busy = True  # before the thread starts, so a second request can't slip in
    task_id = app.add_async_task("factory_run", {"project": project["id"], "item": item["item_id"]})

    def work():
        try:
            asyncio.run(factory_run.run(payload))
        finally:
            factory_run.busy = False
            app.complete_async_task(task_id)

    threading.Thread(target=work, name="factory-run", daemon=True).start()
    yield {"type": "accepted", "project": project["id"], "item": item["item_id"]}


@app.entrypoint
async def invoke(payload: dict):
    async for event in _with_heartbeat(_invoke(payload)):
        yield event


async def _invoke(payload: dict):
    global _repo_ready, _agent_busy

    action = payload.get("action", "prompt")
    if action == "factory_run":
        for event in _start_factory_run(payload):
            yield event
        return
    if factory_run.busy and action not in ("diff", "preview", "preview_status"):
        yield {"type": "error", "message": "this sandbox is working a factory task; only diff and preview are available"}
        return
    _repo_ready = _repo_ready or factory_run.repo_ready
    if action == "exec":
        command = payload.get("command")
        if not _repo_ready:
            yield {"type": "error", "message": "this session has no repo checked out yet"}
        elif not isinstance(command, str) or not command.strip():
            yield {"type": "error", "message": "exec needs a non-empty 'command'"}
        elif _agent_busy:
            yield {"type": "error", "message": "the agent is working in the repo - run your command when it finishes"}
        else:
            async for event in terminal.run(command, payload.get("timeout") or terminal.DEFAULT_TIMEOUT_SECONDS):
                yield event
        return

    if action == "exec_kill":
        killed = await terminal.kill(str(payload.get("id", "")))
        yield {"type": "status", "message": "stopped" if killed else "no running command with that id"}
        return

    if action in ("preview", "preview_status", "preview_start", "preview_stop"):
        async for event in _preview_action(action, payload):
            yield event
        return

    if action == "diff":
        if not _repo_ready:
            yield {"type": "error", "message": "this session has no repo checked out yet"}
            return
        try:
            yield {"type": "diff", **workspace.branch_diff()}
        except Exception as exc:  # noqa: BLE001 - surface git failures to the client
            yield {"type": "error", "message": f"failed to compute diff: {exc}"}
        return

    prompt = payload.get("prompt") or payload.get("task")
    if action == "open_pr":
        if not _repo_ready:
            yield {"type": "error", "message": "this session has no repo checked out yet"}
            return
        extra = f" Additional instructions from the user: {prompt}" if prompt else ""
        prompt = "The user has reviewed your changes and asked you to open the pull request now." + extra
    elif action != "prompt":
        yield {"type": "error", "message": f"unknown action '{action}'"}
        return

    if not isinstance(prompt, str) or not prompt.strip():
        yield {"type": "error", "message": "payload must include a non-empty 'prompt' string"}
        return

    if not _repo_ready:
        repo_url = payload.get("repo_url")
        if not repo_url:
            yield {"type": "error", "message": "first message in a session must include 'repo_url'"}
            return
        base_branch = payload.get("base_branch", "main")
        os.environ["REPO_URL"] = repo_url

        yield {"type": "status", "message": f"cloning {repo_url} ({base_branch})..."}
        try:
            ensure_repo(repo_url, base_branch, prompt)
        except Exception as exc:  # noqa: BLE001 - surface any clone failure to the client
            yield {"type": "error", "message": f"failed to set up repo: {exc}"}
            return
        _repo_ready = True
        # The first Chromium launch in a fresh sandbox is slow; get it out of the
        # way in the background so the first screenshot doesn't pay for it.
        threading.Thread(target=preview.warm_up, daemon=True).start()

    if terminal.is_running():
        yield {"type": "error", "message": "a command you started is still running in the terminal - stop it or wait for it to finish first"}
        return

    usage = _new_usage()
    github.pr_requested = action == "open_pr"
    _agent_busy = True
    try:
        async for event in model_stream(agent, prompt):
            for client_event in _client_events(event, usage):
                yield client_event
    except Exception as exc:  # noqa: BLE001 - report agent failures to the client instead of dropping the stream
        yield {"type": "error", "message": f"agent failed: {exc}"}
    finally:
        github.pr_requested = False
        _agent_busy = False
    yield {"type": "done", **usage, "branch": workspace.current_branch()}


if __name__ == "__main__":
    app.run()
