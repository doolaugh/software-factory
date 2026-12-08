"""The factory's heartbeat. Each tick:

    1. reap    - items whose agent stopped renewing its lock go back in the
                 queue (or to FAILED once they've used up their attempts)
    2. cleanup - shut down sandboxes that reported they were finished
    3. sync    - pull new and changed issues from each project's tracker
    4. dispatch- give READY items to fresh sandboxes, up to each project's
                 agent limit

Ticks may overlap (the schedule, a webhook, and the CLI can all trigger one)
because every decision that matters is a conditional write in store.py.
"""

import json
import os
import re
import time
import uuid

import boto3
from botocore.config import Config

from . import board, metrics, store, sync, trackers
from . import config
from .config import REGION, project_setting, token_budget

# Never retry an invocation: a retry would start the same task twice.
_RUNTIME_CONFIG = Config(connect_timeout=10, read_timeout=120, retries={"total_max_attempts": 1})


def _runtime():
    return boto3.client("bedrock-agentcore", region_name=REGION, config=_RUNTIME_CONFIG)


def new_session_id() -> str:
    # runtimeSessionId must be at least 33 characters.
    return f"factory-{uuid.uuid4()}-{uuid.uuid4().hex[:8]}"


def start_agent(session_id: str, payload: dict) -> None:
    """Start a sandbox on the task and return once it has accepted it. The
    agent then runs in the background of its session (see agent/factory_run.py)."""
    response = _runtime().invoke_agent_runtime(
        agentRuntimeArn=os.environ["AGENT_RUNTIME_ARN"], runtimeSessionId=session_id,
        payload=json.dumps(payload).encode(), qualifier="DEFAULT",
    )
    for raw in response["response"].iter_lines():
        line = raw.decode("utf-8", "replace").strip()
        if line.startswith("data:"):
            line = line[5:].strip()
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "accepted":
            return
        if isinstance(event, dict) and event.get("type") == "error":
            raise RuntimeError(event.get("message", "the sandbox refused the task"))
    raise RuntimeError("the sandbox closed the stream without accepting the task")


def stop_session(session_id: str) -> None:
    _runtime().stop_runtime_session(
        agentRuntimeArn=os.environ["AGENT_RUNTIME_ARN"], runtimeSessionId=session_id, qualifier="DEFAULT")


def reap(projects: dict) -> int:
    """Recover items held by agents that died (their lock lease ran out)."""
    now, reaped = int(time.time()), 0
    for status in store.ACTIVE:
        for item in store.query_status(status):
            if item.get("lock_expires", 0) >= now:
                continue
            project = projects.get(item["project_id"], {})
            exhausted = item.get("attempts", 0) >= project_setting(project, "max_attempts")
            error = "the agent's sandbox stopped responding (lock expired)"
            if not store.expire_lock(item, store.FAILED if exhausted else store.READY, error):
                continue  # it renewed in time, or another tick got here first
            reaped += 1
            if item.get("session_id"):
                store.session_finished(item["session_id"])
            store.add_event(item["project_id"], item["item_id"], "reaped",
                            error + ("; giving up" if exhausted else "; queued for another agent"))
            metrics.emit("LocksReaped", project=item["project_id"])
            if exhausted:
                metrics.emit("ItemsFailed", project=item["project_id"])
                if project:
                    board.reflect(project, item["item_id"], board.FAILED, comment=(
                        f"The factory gave up on this after {item.get('attempts')} attempts: {error}. "
                        "Comment `/factory retry` to try again."))
    return reaped


def cleanup_sessions(stop=None) -> int:
    stop = stop or stop_session
    stopped = 0
    for session_id in store.finished_sessions():
        try:
            stop(session_id)
        except Exception as exc:  # noqa: BLE001 - already gone is fine
            print(f"stop {session_id}: {exc}")
        store.forget_session(session_id)
        stopped += 1
    return stopped


def _deps_done(project: dict, item: dict, cache: dict) -> bool:
    """True when every issue this item depends on is finished."""
    for dep in item.get("deps") or []:
        key = (project["id"], dep)
        if key not in cache:
            dep_item = store.get_item(project["id"], dep)
            if dep_item:
                cache[key] = dep_item["status"] == store.DONE
            else:  # not a factory item: ask the tracker whether it's closed
                try:
                    issue = trackers.for_project(project).get_issue(dep)
                    cache[key] = issue is None or not issue.open
                except Exception as exc:  # noqa: BLE001
                    print(f"could not check dependency {dep}: {exc}")
                    cache[key] = False
        if not cache[key]:
            return False
    return True


def _show_waiting(project: dict, item: dict, waiting: bool) -> None:
    """Keep `factory:blocked` on a queued item's issue in step with whether a dependency holds it.
    The item remembers that the label is there (`board.BLOCKED_MARK`), so a tick that finds nothing
    changed makes no tracker call. The marker follows the tracker: a label call that failed leaves
    it as it was and is made again on the next tick."""
    if waiting == bool(item.get(board.BLOCKED_MARK)):
        return
    pid, item_id = item["project_id"], item["item_id"]
    if not board.set_label(project, item_id, board.BLOCKED, waiting):
        return
    if waiting:
        store.update_unlocked(pid, item_id, (store.READY,), **{board.BLOCKED_MARK: True})
    else:
        store.update_unlocked(pid, item_id, (store.READY,), removes=(board.BLOCKED_MARK,))


RESUME_LINK_SECONDS = 3600


def resume_links(project: dict, item: dict) -> dict | None:
    """Links to what an earlier attempt at this item left (its work as a patch, and its progress
    note), for the sandbox that continues it. The sandbox's own role can only write to the bucket,
    so it is handed exactly these two objects, for an hour, and nothing else. None when there is
    nothing to continue from."""
    attempt = item.get("resume_attempt")
    if not attempt or not config.BUCKET_NAME:
        return None
    try:
        s3 = boto3.client("s3", region_name=REGION, config=Config(signature_version="s3v4"))
        prefix = f"runs/{project['id']}/{item['item_id']}/attempt-{int(attempt)}"
        link = lambda name: s3.generate_presigned_url(  # noqa: E731
            "get_object", Params={"Bucket": config.BUCKET_NAME, "Key": f"{prefix}/{name}"}, ExpiresIn=RESUME_LINK_SECONDS)
        return {"attempt": int(attempt), "patch": link("resume.patch"), "note": link("progress.md")}
    except Exception as exc:  # noqa: BLE001 - the attempt starts from the base branch instead
        print(f"could not link the earlier attempt's work for {project['id']}/{item.get('item_id')}: {exc}")
        return None


DEPS_LINK_SECONDS = 900        # the sandbox starts downloading the moment it starts; the link need not outlive that
_HEX_40, _HEX_64 = re.compile(r"[0-9a-f]{40}"), re.compile(r"[0-9a-f]{64}")


def deps_link(project: dict, item: dict) -> dict | None:
    """A link to the project's current dependency cache archive (what a sandbox recorded on the
    project as `deps_cache` once its upload completed), for the sandbox that starts on this item.
    The sandbox's own role can only write to the bucket, so that one project's sandbox can't read
    another's packages; it is handed exactly this one object, for 15 minutes. The object key is
    built here from the project id and the recorded key and checksum, and only when those are plain
    hex: sandboxes can write the table, and this role may read all of `deps/*`, so a path stored in
    the record is never signed. None when the setting is off, nothing is recorded, or the item is a
    PRD (a planning run installs nothing)."""
    record = project.get("deps_cache")
    if not project_setting(project, "cache_dependencies") or not config.BUCKET_NAME or not isinstance(record, dict):
        return None
    if item.get("kind") == "prd":
        return None
    key, sha256 = record.get("key"), record.get("sha256")
    if not (isinstance(key, str) and _HEX_40.fullmatch(key) and isinstance(sha256, str) and _HEX_64.fullmatch(sha256)):
        return None
    try:
        s3 = boto3.client("s3", region_name=REGION, config=Config(signature_version="s3v4"))
        url = s3.generate_presigned_url(
            "get_object", Params={"Bucket": config.BUCKET_NAME, "Key": f"deps/{project['id']}/{key}/{sha256}.tgz"},
            ExpiresIn=DEPS_LINK_SECONDS)
        return {"key": key, "sha256": sha256, "bytes": int(record.get("bytes") or 0), "url": url}
    except Exception as exc:  # noqa: BLE001 - the run installs its dependencies instead
        print(f"could not link the dependency cache for {project['id']}: {exc}")
        return None


def agent_payload(project: dict, item: dict, slot: int) -> dict:
    return {
        "resume": resume_links(project, item),
        "deps_cache": deps_link(project, item),
        "action": "factory_run",
        "project": {k: v for k, v in project.items() if k not in ("pk", "sk")},
        "item": {k: item.get(k) for k in ("item_id", "kind", "title", "body", "url", "labels", "deps", "attempts",
                                          "rework", "branch", "pr_number", "plan", "plan_issues", "plan_unlinked", "steer_seen",
                                          "resume_attempt", "resume_reason", "target_branch")},
        "lock": {"owner": item["lock_owner"], "fence": item["fence"], "slot": slot},
    }


def dispatch(projects: dict, start=None, deadline: float | None = None) -> int:
    """Hand READY items to new sandboxes. Returns how many were started."""
    start = start or start_agent
    started, full, deps_cache, spent = 0, set(), {}, {}
    for item in store.query_status(store.READY):
        if deadline and time.time() > deadline:
            break
        pid, item_id = item["project_id"], item["item_id"]
        project = projects.get(pid)
        if not project or project_setting(project, "paused"):
            continue
        if pid in full:     # nothing more starts here this tick; its label still says whether a dependency holds it
            _show_waiting(project, item, not _deps_done(project, item, deps_cache))
            continue
        if item.get("attempts", 0) >= project_setting(project, "max_attempts"):
            if store.update_unlocked(pid, item_id, (store.READY,), status=store.FAILED, removes=(board.BLOCKED_MARK,)):
                metrics.emit("ItemsFailed", project=pid)
                board.reflect(project, item_id, board.FAILED, comment=(
                    f"The factory gave up on this after {item.get('attempts')} attempts"
                    + (f": {item['error']}" if item.get("error") else "") + ". Comment `/factory retry` to try again."))
            continue
        if item.get("target_error"):  # its `base:` labels can't be followed: it waits, unfailed, for a sync that finds them fixed
            _show_waiting(project, item, False)
            continue
        if not _deps_done(project, item, deps_cache):
            _show_waiting(project, item, True)
            continue
        budget = token_budget(project)
        if budget is not None:        # None is "no limit": the tokens a project has used never hold its work back
            if pid not in spent:
                usage = store.get_usage(pid)
                spent[pid] = usage["input_tokens"] + usage["output_tokens"]
            if spent[pid] >= budget:      # the month's budget is used up: queued work waits for next month or a higher cap
                _show_waiting(project, item, False)
                continue

        session_id = new_session_id()
        slot = store.acquire_slot(pid, project_setting(project, "max_agents"), session_id)
        if slot is None:
            full.add(pid)
            _show_waiting(project, item, False)
            continue
        claimed = store.claim_item(pid, item_id, session_id, slot=slot)
        if claimed is None:  # another dispatcher locked it between our query and now
            store.release_slot(pid, slot, session_id)
            continue

        try:
            start(session_id, agent_payload(project, claimed, slot))
        except Exception as exc:  # noqa: BLE001 - put the item back for the next tick
            store.update_locked(pid, item_id, session_id, claimed["fence"], status=store.READY, release=True,
                                error=f"could not start a sandbox: {exc}"[:1000])
            store.release_slot(pid, slot, session_id)
            store.session_finished(session_id)
            store.add_event(pid, item_id, "start_failed", str(exc))
            _show_waiting(project, claimed, False)
            continue

        started += 1
        what = "rework" if claimed.get("rework") else ("planning" if claimed.get("kind") == "prd" else "work")
        store.add_event(pid, item_id, "claimed", f"agent {session_id[:16]} started {what} (attempt {claimed['attempts']})",
                        session_id=session_id, fence=claimed["fence"], slot=slot)
        metrics.emit("ItemsStarted", project=pid)
        board.reflect(project, item_id, board.IN_PROGRESS)       # takes `factory:blocked` off with the other state labels
        if claimed.get(board.BLOCKED_MARK):                      # the agent holds the item: a write to it goes through its lock
            store.update_locked(pid, item_id, session_id, claimed["fence"], **{board.BLOCKED_MARK: False})
    return started


def tick(do_sync: bool = True, deadline: float | None = None) -> dict:
    projects = {p["id"]: p for p in store.list_projects()}
    result = {"reaped": reap(projects), "stopped": cleanup_sessions(), "synced": 0, "started": 0}
    if store.get_settings().get("paused"):
        return {**result, "paused": True}

    now = time.time()
    for project in projects.values():
        due = project.get("last_synced", 0) + project_setting(project, "poll_seconds") <= now
        if not do_sync or not due or project_setting(project, "paused"):
            continue
        try:
            sync.sync_project(project)
            result["synced"] += 1
            sync.check_conflicts(project)
            sync.auto_merge(project)
            sync.merge_queue(project)
        except Exception as exc:  # noqa: BLE001 - one broken tracker must not stall the others
            print(f"sync failed for {project['id']}: {exc}")
            metrics.emit("SyncErrors", project=project["id"])

    result["started"] = dispatch(projects, deadline=deadline)
    return result
