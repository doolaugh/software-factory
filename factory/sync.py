"""Bring tracker state into the factory: issues become work items, and
things that happen to a pull request (merge, review, CI) move its item.

Nothing here touches an item an agent is holding. Every status change goes
through store.update_unlocked, which only applies when the item is in an
expected status and carries no live lock.
"""

import json
import time

from . import board, convert, http, metrics, secrets, store, target, trackers
from .config import project_setting
from .trackers.github import GitHub, repo_from_url


def issue_fields(project: dict, issue: trackers.Issue, tracker) -> dict:
    """What an item takes from its issue. `deps` are the ids of the issues the tracker's own
    dependency links say it waits for, and nothing else: the description is not read for them.
    `deps_info` is what the tracker said about each of them when this was read ({id: {title, url,
    open}}), so that one the factory has no item for can still be named, linked to and seen to
    be open or closed (`store.unfinished_deps`). A tracker without such links (`can_depend` is
    False) gives none. Whatever the tracker raises while its links are read is raised from here:
    see `_store_issue`."""
    blockers = [blocker for blocker in tracker.blocked_by(issue) if blocker] if tracker.can_depend else []
    return {**_own_fields(project, issue),
            "deps": [str(blocker.id) for blocker in blockers],
            "deps_info": {str(blocker.id): {"title": blocker.title or "", "url": blocker.url or "", "open": bool(blocker.open)}
                          for blocker in blockers}}


def _own_fields(project: dict, issue: trackers.Issue) -> dict:
    """The fields an issue carries itself: everything but what it waits for."""
    return {
        "title": issue.title, "body": issue.body, "url": issue.url, "labels": issue.labels,
        "priority": 5 if issue.priority is None else issue.priority,
        "kind": "prd" if project_setting(project, "prd_label") in issue.labels else "task",
    }


class LinksUnread(RuntimeError):
    """An issue's dependency links couldn't be read, and it isn't an item yet: it is not queued.
    The message is the reason."""


def _store_issue(project: dict, issue: trackers.Issue, tracker) -> dict | None:
    """Create or refresh the item of an issue that carries the trigger label, and return the
    item as it was before (None: it is new), as `store.upsert_item` does.

    When the issue's dependency links can't be read, nothing is known about what it waits for,
    and an empty list is never stored in place of an answer. An item that exists keeps the
    `deps` and `deps_info` it has and gets the rest refreshed. An issue that isn't an item yet
    is left out (LinksUnread): queued without its dependencies it could start early.

    The issue's `base:<branch>` label is stored as the item's target (`_target_fields`): with a
    new item, and on an existing one for as long as no work on it has started (`_retarget`)."""
    pid = project["id"]
    try:
        fields = issue_fields(project, issue, tracker)
    except Exception as exc:  # noqa: BLE001 - whatever stopped the read, the stored dependencies stand
        reason = str(exc)[:300] or type(exc).__name__
        print(f"could not read the dependency links of {pid}/{issue.id}: {reason}")
        if store.get_item(pid, issue.id) is None:
            raise LinksUnread(f"its dependency links couldn't be read ({reason})") from exc
        fields = _own_fields(project, issue)
    wanted = _target_fields(project, issue)
    before = store.upsert_item(pid, issue.id, fields, new=wanted)
    if before is not None:
        _retarget(pid, issue.id, before, wanted)
    return before


_TARGET_FIELDS = ("target_branch", "target_error")


def _target_fields(project: dict, issue: trackers.Issue) -> dict:
    """The target fields an issue's labels ask for (factory/target.py), holding only those that
    apply: `target_branch` for one valid `base:` label that names another branch than the
    project's `base_branch`, `target_error` for labels that can't be followed. An issue without
    a `base:` label, or with the project's own base branch in it, gives none."""
    branch, reason = target.read(issue.labels)
    wanted = {}
    if branch and branch != project_setting(project, "base_branch"):
        wanted["target_branch"] = branch
    if reason:
        wanted["target_error"] = reason
    return wanted


def _started(item: dict) -> bool:
    """Whether work on an item has begun: an agent holds it, or it has a branch or a pull
    request (opened, or waiting for a person to open it)."""
    return item.get("status") in store.ACTIVE or bool(item.get("branch") or item.get("pr_number") or item.get("pending_pr"))


def _retarget(pid: str, item_id: str, item: dict, wanted: dict) -> None:
    """Bring the target fields of an existing item in line with its issue's labels, removing
    one that no longer applies. Only until work on it starts: a label changed after that does
    not move the work, so a started item keeps what it has. Nothing is written when nothing
    changes, or to an item that holds a live lock."""
    if _started(item):
        return
    sets = {key: value for key, value in wanted.items() if item.get(key) != value}
    removes = tuple(key for key in _TARGET_FIELDS if key in item and key not in wanted)
    if sets or removes:
        store.update_unlocked(pid, item_id, (store.READY, store.FAILED, store.CANCELLED), removes=removes, **sets)


def _convert_once(project: dict, tracker) -> None:
    """Make sure the project's stored dependencies have been written to the tracker as links
    (convert.link_stored_deps, once per project) before anything is read back from there: read
    first, an item that waits because of a line in its description would stop waiting. If the
    conversion is cut short it raises, and the caller reads nothing."""
    if not project.get(convert.MARKER):     # set: nothing to do, and no need to ask the store
        convert.link_stored_deps(project, tracker)


# An item the factory took back still has the trigger label for a moment (longer when the
# tracker refuses the removal). A sync that sees "cancelled, but labelled" must not read that as
# "someone wants it again", so the item says where its own removal stands, in `unlabelling`:
UNLABEL_PENDING = "pending"     # not known to have gone through: a label on the issue is the factory's to remove
UNLABEL_REMOVED = "removed"     # the tracker accepted it; until a sync sees the label gone, a listing that
#                                 still shows it may be stale, so it is checked against the issue itself
_UNLABEL = ("unlabelling", "unlabel_error")


def unlabel(project: dict, item_id: str, tracker=None) -> bool:
    """The tracker half of taking an item back: remove the trigger label, first, then the
    factory's state labels. Safe to repeat. A refusal is kept on the item (`unlabel_error`) and
    in its history once per reason; the next sync tries again. True when the label came off."""
    pid, label = project["id"], project_setting(project, "trigger_label")
    try:
        tracker = tracker or trackers.for_project(project)
        tracker.remove_label(item_id, label)
    except Exception as exc:  # noqa: BLE001 - the item is cancelled either way; a sync retries
        reason = str(exc)[:300] or type(exc).__name__
        if (store.get_item(pid, item_id) or {}).get("unlabel_error") != reason \
                and store.update_unlocked(pid, item_id, (store.CANCELLED,), unlabel_error=reason):
            store.add_event(pid, item_id, "unlabel_failed", f"couldn't remove the '{label}' label in the tracker ({reason}); trying again on each sync")
        return False
    store.update_unlocked(pid, item_id, (store.CANCELLED,), unlabelling=UNLABEL_REMOVED, removes=("unlabel_error",))
    board.reflect(project, item_id, None, tracker=tracker)
    return True


def cancel(project: dict, item_id: str, message: str) -> bool:
    """Take an item back from the agents. The issue stays open but loses the trigger
    label (and any factory state label), so it is an ordinary backlog issue again.
    Until that removal is known to have happened the item is marked `unlabelling`, so a
    sync doesn't read the label as "wanted again" and queue it straight back.
    False when an agent holds the item or it is finished."""
    if not store.update_unlocked(project["id"], item_id, (store.READY, store.FAILED, store.IN_REVIEW), status=store.CANCELLED,
                                 unlabelling=UNLABEL_PENDING, resume_attempt=None, resume_reason=None,
                                 removes=(board.BLOCKED_MARK,)):
        return False
    store.add_event(project["id"], item_id, "cancelled", message)
    unlabel(project, item_id)
    return True


def stop(project: dict, item_id: str, message: str) -> dict | None:
    """Take an item back from the agents whether it is waiting or being worked on right now.
    Like `cancel`, the issue stays open and becomes a backlog issue again. For an item an agent
    holds, the agent loses its lock: it stops at its next step without pushing or opening
    anything, and `session_id` in the result is its sandbox, for the caller to shut down.
    None when the item is already finished."""
    pid = project["id"]
    if cancel(project, item_id, message):
        return {"was": "waiting", "session_id": None}
    item = store.get_item(pid, item_id)
    if not item or item["status"] not in store.ACTIVE:
        return None
    if not store.revoke_lock(item, store.CANCELLED, unlabelling=UNLABEL_PENDING, resume_attempt=None, resume_reason=None):
        # The agent finished or failed in the moment between reading and writing.
        return {"was": "waiting", "session_id": None} if cancel(project, item_id, message) else None
    owner = item.get("lock_owner") or ""
    if item.get("slot") is not None and owner:
        store.release_slot(pid, int(item["slot"]), owner)      # let the next queued item start
    store.add_event(pid, item_id, "cancelled", message)
    unlabel(project, item_id)
    return {"was": "working", "session_id": item.get("session_id") or owner or None}


def requeue(project: dict, item_id: str, message: str) -> bool:
    """Queue a failed or cancelled item again, putting back the trigger label a cancel removed."""
    if not store.update_unlocked(project["id"], item_id, (store.FAILED, store.CANCELLED), status=store.READY, attempts=0,
                                 removes=_UNLABEL):
        return False
    store.add_event(project["id"], item_id, "queued", message)
    board.reflect(project, item_id, project_setting(project, "trigger_label"), previous=())
    return True


def sync_project(project: dict, tracker=None) -> dict:
    """Reconcile one project with its tracker. Returns counts for logging.

    What each item waits for is read from the tracker's dependency links on every sync, so a
    link a person adds or removes there holds or releases an item no agent has started from the
    next one. The first sync of a project writes its stored dependencies to the tracker as links
    before reading any (`_convert_once`); if that is cut short, the sync fails and stores nothing."""
    tracker = tracker or trackers.for_project(project)
    pid, label = project["id"], project_setting(project, "trigger_label")
    counts = {"new": 0, "done": 0, "cancelled": 0, "requeued": 0}
    _convert_once(project, tracker)

    seen = set()
    for issue in tracker.list_issues(label):
        seen.add(issue.id)
        try:
            before = _store_issue(project, issue, tracker)
        except LinksUnread:
            continue        # not an item yet, and not queued without knowing what it waits for: the next sync asks again
        if before is None:
            counts["new"] += 1
            store.add_event(pid, issue.id, "queued", f"picked up from the tracker: {issue.title}")
            metrics.emit("ItemsQueued", project=pid)
        elif before.get("status") == store.CANCELLED:
            removal = before.get("unlabelling")
            if removal == UNLABEL_PENDING:
                unlabel(project, issue.id, tracker)      # the factory's own removal hasn't landed: finish it
                continue
            if removal == UNLABEL_REMOVED:
                # The tracker took the removal, so either this listing is behind or someone has put
                # the label back since. The issue itself says which.
                fresh = tracker.get_issue(issue.id)
                if fresh is None or label not in fresh.labels:
                    continue
            # The trigger label came back: the issue is wanted again.
            if store.update_unlocked(pid, issue.id, (store.CANCELLED,), status=store.READY, attempts=0, removes=_UNLABEL):
                counts["requeued"] += 1
                store.add_event(pid, issue.id, "queued", "trigger label restored; queued again")

    # Items we track whose issue is no longer open-and-labelled. A planned PRD is among them:
    # closing its issue by hand finishes it, whatever became of its sub-tasks.
    items = store.list_items(pid)
    for item in items:
        if item["status"] == store.CANCELLED and item.get("unlabelling") and item["item_id"] not in seen:
            # The label is seen to be gone: from here on, a label on this issue is someone asking for it.
            store.update_unlocked(pid, item["item_id"], (store.CANCELLED,), removes=_UNLABEL)
        if item["item_id"] in seen or item["status"] in (store.DONE, store.CANCELLED) or item["status"] in store.ACTIVE:
            continue
        issue = tracker.get_issue(item["item_id"])
        if issue is None or not issue.open:
            if store.update_unlocked(pid, item["item_id"], (store.READY, store.IN_REVIEW, store.FAILED, store.PLANNED), status=store.DONE):
                counts["done"] += 1
                store.add_event(pid, item["item_id"], "done", "issue closed in the tracker")
                metrics.emit("ItemsDone", project=pid)
        elif label not in issue.labels:
            if store.update_unlocked(pid, item["item_id"], (store.READY, store.FAILED), status=store.CANCELLED):
                counts["cancelled"] += 1
                store.add_event(pid, item["item_id"], "cancelled", f"'{label}' label removed")

    if any(i["status"] == store.PLANNED for i in items):
        counts["done"] += finish_plans(project, tracker)
    store.update_project(pid, last_synced=int(time.time()))
    return counts


def code_host(project: dict) -> GitHub:
    return GitHub(repo_from_url(project["repo_url"]), secrets.github_token(project))


def open_linked(project: dict, linked: list | None) -> list[dict]:
    """Open the pull requests for the related repositories a change also touched.
    Their branches are already pushed. One that can't be opened is reported in the
    result, not raised: the main pull request still opens and says so."""
    opened, token = [], secrets.github_token(project)
    for link in linked or []:
        entry = {"repo": link["repo"], "branch": link["branch"], "number": None, "url": "", "error": ""}
        try:
            pr = GitHub(link["repo"], token).open_pull_request(link["title"], link["body"], link["branch"], link["base"])
            entry.update(number=pr["number"], url=pr["html_url"])
        except Exception as exc:  # noqa: BLE001
            entry["error"] = str(exc)[:200]
        opened.append(entry)
    return opened


def linked_note(opened: list[dict]) -> str:
    """The paragraph a main pull request carries about its linked ones."""
    if not opened:
        return ""
    lines = [f"- {l['url']}" if l["url"] else f"- {l['repo']}: branch `{l['branch']}` is pushed, but its pull request couldn't be opened ({l['error']})"
             for l in opened]
    return "\n\n**Linked pull requests** (this change spans repositories; merge them together):\n" + "\n".join(lines)


def open_pending_pr(project: dict, item: dict, who: str) -> dict:
    """The review gate's "yes": open the pull request an agent prepared and left
    waiting for a person (projects with approve_before_pr)."""
    pid, item_id = project["id"], item["item_id"]
    pending = item.get("pending_pr")
    if not pending or item.get("status") != store.IN_REVIEW or item.get("pr_number") or not item.get("branch"):
        raise ValueError("That item has no changes waiting for approval.")
    opened = open_linked(project, pending.get("linked"))
    pr = code_host(project).open_pull_request(
        pending["title"], pending["body"] + linked_note(opened), item["branch"],
        pending.get("base") or project_setting(project, "base_branch"))
    if not store.update_unlocked(pid, item_id, (store.IN_REVIEW,), pr_url=pr["html_url"], pr_number=pr["number"],
                                 phase="in review", removes=("pending_pr",), **({"linked_prs": opened} if opened else {})):
        raise RuntimeError("The item changed while the pull request was being opened. Refresh and look again.")
    store.link_pr(pid, pr["number"], item_id)
    store.add_event(pid, item_id, "published", f"pull request opened ({who}): {pr['html_url']}", pr_url=pr["html_url"])
    metrics.emit("PullRequestsOpened", project=pid)
    board.reflect(project, item_id, board.IN_REVIEW, comment=f"A pull request was opened for this: {pr['html_url']}")
    return pr


CONFLICT_FEEDBACK = (
    "This pull request no longer merges cleanly into `{base}`: other work was merged there since this branch was "
    "started, and it changes the same lines. Bring the branch up to date and resolve the conflicts:\n\n"
    "1. `git fetch origin` then `git merge origin/{base}` (merge, don't rebase: the branch is already pushed).\n"
    "2. Resolve every conflict so that BOTH changes survive: keep what `{base}` now does and re-apply what this "
    "issue asked for on top of it. Read both sides before choosing; never just take one side wholesale.\n"
    "3. Leave no conflict markers, commit the merge, and confirm with run_checks that everything still passes.")


def recheck_conflict(project: dict, item: dict) -> bool:
    """Ask GitHub now whether an item flagged as conflicting still is, and clear the flag if it
    merges cleanly. The flag is otherwise only looked at on the next sync, so for a while after an
    agent resolves a conflict (or someone does on GitHub) it says something that is no longer true.
    Returns True when the flag was cleared."""
    if not (item.get("conflicted") and item.get("pr_number") and item.get("status") == store.IN_REVIEW):
        return False
    pr, _ = code_host(project).call("GET", f"/pulls/{int(item['pr_number'])}")
    if pr.get("mergeable") is not True or pr.get("state") != "open":      # still conflicting, or GitHub hasn't worked it out
        return False
    if not store.update_unlocked(project["id"], item["item_id"], (store.IN_REVIEW,), removes=("conflicted", "conflict_key")):
        return False
    store.add_event(project["id"], item["item_id"], "conflict", "the pull request merges cleanly again")
    return True


def check_conflicts(project: dict) -> int:
    """Notice pull requests that stopped merging cleanly (another one merged first)
    and send each back to an agent to merge the base branch in. Returns how many were sent."""
    pid, sent = project["id"], 0
    waiting = [i for i in store.list_items(pid) if i["status"] == store.IN_REVIEW and i.get("pr_number")]
    if not waiting:
        return 0
    host = code_host(project)
    for item in waiting:
        item_id = item["item_id"]
        try:
            pr, _ = host.call("GET", f"/pulls/{int(item['pr_number'])}")
        except Exception as exc:  # noqa: BLE001 - one unreadable pull request must not stop the rest
            print(f"conflict check skipped for {pid}/{item_id}: {exc}")
            continue
        mergeable = pr.get("mergeable")
        if mergeable is None or pr.get("state") != "open":      # GitHub is still working it out
            continue
        if mergeable:
            if item.get("conflicted"):
                store.update_unlocked(pid, item_id, (store.IN_REVIEW,), removes=("conflicted", "conflict_key"))
                store.add_event(pid, item_id, "conflict", "the pull request merges cleanly again")
            continue
        # Act once per (branch tip, base tip): an agent that couldn't fix it isn't asked again
        # until one of them moves.
        key = f"{(pr.get('head') or {}).get('sha')}:{(pr.get('base') or {}).get('sha')}"
        if item.get("conflict_key") == key:
            continue
        base = (pr.get("base") or {}).get("ref") or project_setting(project, "base_branch")
        if not store.update_unlocked(pid, item_id, (store.IN_REVIEW,), conflicted=True, conflict_key=key):
            continue
        store.add_event(pid, item_id, "conflict", f"pull request #{item['pr_number']} conflicts with {base}")
        metrics.emit("Conflicts", project=pid)
        if project_setting(project, "resolve_conflicts") and rework(
                project, item, "merge conflict", CONFLICT_FEEDBACK.format(base=base), conflict_sent=key):
            sent += 1
    return sent


class MergeRefused(RuntimeError):
    """GitHub wouldn't merge a pull request. `status` is the HTTP status it answered with."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def merge_pull_request(project: dict, item: dict, method: str, who: str) -> int:
    """Merge an item's pull request and mark the item done. Raises MergeRefused."""
    pid, item_id, number = project["id"], item["item_id"], int(item["pr_number"])
    try:
        code_host(project).call("PUT", f"/pulls/{number}/merge", {"merge_method": method})
    except http.HttpError as exc:
        try:
            reason = json.loads(exc.body).get("message") or ""
        except ValueError:
            reason = ""
        hints = {405: "GitHub won't merge it yet", 409: "the branch changed while merging; look again",
                 403: "the factory's token isn't allowed to merge here",
                 404: "the pull request wasn't found, or the token can't write to this repository"}
        raise MergeRefused(f"Pull request #{number} wasn't merged: {hints.get(exc.status, f'HTTP {exc.status}')}"
                           + (f" ({reason})" if reason else "") + ".", exc.status) from None
    store.add_event(pid, item_id, "merged", f"pull request #{number} merged {who} ({method})")
    process_event(project, {"kind": "pr_closed", "pr_number": number, "merged": True})
    return number


MERGE_METHODS = ("squash", "merge", "rebase")
_CI_PASSED = ("success", "neutral", "skipped")


def ci_state(host, sha: str) -> str:
    """What the repository's own CI says about a commit: "passed" (also when it has no CI),
    "pending" while anything is still running, or "failed"."""
    runs, _ = host.call("GET", f"/commits/{sha}/check-runs?per_page=100")
    combined, _ = host.call("GET", f"/commits/{sha}/status")
    runs = (runs or {}).get("check_runs") or []
    statuses = [s.get("state") for s in (combined or {}).get("statuses") or []]
    if any(r.get("status") == "completed" and r.get("conclusion") not in _CI_PASSED for r in runs) \
            or any(state in ("failure", "error") for state in statuses):
        return "failed"
    if any(r.get("status") != "completed" for r in runs) or "pending" in statuses:
        return "pending"
    return "passed"


def auto_merge(project: dict) -> int:
    """For a project with `auto_merge` on: put each finished pull request in the merge queue
    (see merge_queue), so work that depends on it starts without a person merging it first.
    One is queued once it is open, merges cleanly, and the repository's CI has finished without
    a failure. A conflicted one is left to check_conflicts, and one with failing CI to the
    rework its failure starts. Each state of the branch is queued once: a pull request the
    queue dropped (GitHub refused the merge, someone chose "Stop merging") waits for a person
    until an agent pushes to it again. Returns the item ids it queued, and those GitHub
    couldn't yet say merge cleanly ("unknown": worth asking again in a few seconds)."""
    result = {"queued": [], "unknown": []}
    if not project_setting(project, "auto_merge"):
        return result
    pid = project["id"]
    # With linked pull requests in other repositories, a person merges them together.
    waiting = [i for i in store.list_items(pid) if i["status"] == store.IN_REVIEW and i.get("pr_number")
               and not i.get("automerge") and not i.get("linked_prs")]
    if not waiting:
        return result
    host = code_host(project)
    for item in waiting:
        item_id = item["item_id"]
        try:
            pr, _ = host.call("GET", f"/pulls/{int(item['pr_number'])}")
            sha = (pr.get("head") or {}).get("sha")
            if pr.get("state") == "open" and pr.get("mergeable") is None and item.get("auto_merge_sha") != sha:
                result["unknown"].append(item_id)      # GitHub works it out after it is first asked
                continue
            if pr.get("state") != "open" or pr.get("mergeable") is not True or not sha or item.get("auto_merge_sha") == sha:
                continue
            if ci_state(host, sha) != "passed":
                continue
        except Exception as exc:  # noqa: BLE001 - one unreadable pull request must not stop the rest
            print(f"auto-merge check skipped for {pid}/{item_id}: {exc}")
            continue
        if store.update_unlocked(pid, item_id, (store.IN_REVIEW,), automerge="squash", auto_merge_sha=sha):
            store.add_event(pid, item_id, "automerge", "queued to merge on its own (this project merges finished pull requests automatically)")
            result["queued"].append(item_id)
    return result


PR_READY_RETRIES = 2        # times a "pull request may be ready" event is looked at again...
PR_READY_DELAY = 10         # ...this many seconds apart


def pr_ready(project: dict, event: dict) -> dict | None:
    """A factory pull request was opened or pushed to, or its CI passed: merge it now if it is
    due to be merged on its own, without waiting for the next sync. Returns the event to
    look at again in PR_READY_DELAY seconds when it is too early to tell, or None. Too early
    means GitHub hasn't yet worked out whether the pull request merges (it starts when first
    asked), or the agent that pushed hasn't finished handing the item over."""
    pid = project["id"]
    items = [i for i in (store.item_for_pr(pid, number) for number in event.get("pr_numbers") or []) if i]
    if not items:
        return None      # not a pull request the factory opened
    unknown = set(auto_merge(project)["unknown"])
    merge_queue(project)
    if not project_setting(project, "auto_merge"):
        return None
    early = [i for i in items if i["item_id"] in unknown or i["status"] in store.ACTIVE]
    attempt = int(event.get("attempt") or 0)
    return {**event, "attempt": attempt + 1} if early and attempt < PR_READY_RETRIES else None


def merge_queue(project: dict) -> dict:
    """Work through the items someone asked to have merged as soon as they can be
    (their `automerge` attribute holds the merge method). One pass: merge every pull
    request that merges cleanly, oldest first, and send each conflicted one back to an
    agent to bring up to date; it stays queued and is merged on a later pass, once the
    agent's fix is back in review. An item leaves the queue when it merges or when it
    needs a person (GitHub refuses the merge, the agent couldn't resolve the conflict,
    the item failed). Returns the item ids that were merged, are being fixed, are
    waiting on GitHub, and were stopped."""
    pid = project["id"]
    result = {"merged": [], "fixing": [], "waiting": [], "stopped": []}
    queued = [i for i in store.list_items(pid) if i.get("automerge")]
    if not queued:
        return result
    host = code_host(project)

    def stop(item, why):
        store.update_unlocked(pid, item["item_id"], (item["status"],), removes=("automerge",))
        store.add_event(pid, item["item_id"], "automerge", f"left the merge queue: {why}")
        result["stopped"].append(item["item_id"])

    for item in sorted(queued, key=lambda i: int(i.get("pr_number") or 0)):
        item_id, status = item["item_id"], item["status"]
        if status in (store.READY, *store.ACTIVE):          # an agent has it, or is about to
            result["fixing"].append(item_id)
            continue
        if status != store.IN_REVIEW or not item.get("pr_number"):
            if status not in (store.DONE, store.CANCELLED):
                stop(item, "the item failed and needs a person" if status == store.FAILED else "it has no open pull request")
            else:
                store.update_unlocked(pid, item_id, (status,), removes=("automerge",))
            continue
        number = int(item["pr_number"])
        method = item["automerge"] if item["automerge"] in MERGE_METHODS else "squash"
        try:
            pr, _ = host.call("GET", f"/pulls/{number}")
        except Exception as exc:  # noqa: BLE001 - one unreadable pull request must not stop the rest
            print(f"merge queue skipped {pid}/{item_id}: {exc}")
            result["waiting"].append(item_id)
            continue
        if pr.get("merged") or pr.get("state") != "open":    # merged or closed on GitHub in the meantime
            process_event(project, {"kind": "pr_closed", "pr_number": number, "merged": bool(pr.get("merged"))})
            result["merged" if pr.get("merged") else "stopped"].append(item_id)
            continue
        mergeable = pr.get("mergeable")
        if mergeable is None:                                # GitHub is still working it out
            result["waiting"].append(item_id)
            continue
        if mergeable:
            if item.get("auto_merge_sha"):
                # Queued by the project's auto_merge, not by a person who looked at it: an agent may
                # have pushed since, so don't merge ahead of the repository's CI.
                try:
                    settled = ci_state(host, (pr.get("head") or {}).get("sha")) == "passed"
                except Exception as exc:  # noqa: BLE001
                    print(f"merge queue skipped {pid}/{item_id}: {exc}")
                    settled = False
                if not settled:
                    result["waiting"].append(item_id)
                    continue
            try:
                merge_pull_request(project, item, method, "by the merge queue")
                result["merged"].append(item_id)
            except MergeRefused as exc:
                # A pull request merged a moment ago can make this one conflict before GitHub
                # has noticed. Look again: only a refusal of a still-mergeable one is final.
                try:
                    again, _ = host.call("GET", f"/pulls/{number}")
                except Exception:  # noqa: BLE001
                    again = {}
                if again.get("mergeable") is True or exc.status not in (405, 409):
                    stop(item, str(exc))
                else:
                    result["waiting"].append(item_id)
            continue
        # It conflicts with the base branch. Ask an agent once per (branch tip, base tip).
        key = f"{(pr.get('head') or {}).get('sha')}:{(pr.get('base') or {}).get('sha')}"
        base = (pr.get("base") or {}).get("ref") or project_setting(project, "base_branch")
        if item.get("conflict_sent") == key:
            stop(item, f"an agent couldn't resolve its conflict with {base}")
            continue
        if item.get("conflict_key") != key:
            store.update_unlocked(pid, item_id, (store.IN_REVIEW,), conflicted=True, conflict_key=key)
            store.add_event(pid, item_id, "conflict", f"pull request #{number} conflicts with {base}")
            metrics.emit("Conflicts", project=pid)
        if rework(project, item, "merge conflict", CONFLICT_FEEDBACK.format(base=base), conflict_sent=key):
            result["fixing"].append(item_id)
        else:
            stop(item, "it has a merge conflict and has been reworked as many times as the project allows")
    return result


def rework(project: dict, item: dict, source: str, feedback: str, **attrs) -> bool:
    """Send an item whose pull request needs changes back to the queue. The
    next agent checks out the same branch and addresses `feedback`. `attrs` are
    set on the item along with the move."""
    pid, item_id = project["id"], item["item_id"]
    rounds = item.get("rework_count", 0)
    if rounds >= project_setting(project, "max_rework_rounds"):
        if not item.get("rework_exhausted"):
            store.update_unlocked(pid, item_id, (store.IN_REVIEW, store.FAILED), rework_exhausted=True)
            board.reflect(project, item_id, board.IN_REVIEW, previous=(), comment=(
                f"The factory has already reworked this pull request {rounds} times and won't try again on its own. "
                "A person should take it from here, or comment `/factory fix <instructions>` after raising "
                "`max_rework_rounds` for the project."))
        return False
    moved = store.update_unlocked(
        pid, item_id, (store.IN_REVIEW, store.FAILED), status=store.READY, attempts=0, rework_count=rounds + 1,
        rework={"source": source, "feedback": feedback[:20000], "branch": item.get("branch"),
                "pr_number": item.get("pr_number")}, **attrs,
    )
    if moved:
        store.add_event(pid, item_id, "rework", f"queued for rework ({source})", feedback=feedback[:1500])
        metrics.emit("ItemsReworked", project=pid)
    return moved


def _command(project: dict, event: dict) -> None:
    pid = project["id"]
    item = store.item_for_pr(pid, event["number"]) if event.get("is_pr") else store.get_item(pid, str(event["number"]))
    if not item:
        return
    item_id = item["item_id"]
    verb, _, rest = event.get("command", "").partition(" ")
    verb = verb.lower()
    if verb == "retry":
        requeue(project, item_id, f"retry requested by {event.get('user')}")
    elif verb == "fix" and rest.strip():
        rework(project, {**item, "rework_exhausted": False, "rework_count": min(
            item.get("rework_count", 0), project_setting(project, "max_rework_rounds") - 1)},
            f"comment from {event.get('user')}", rest.strip())
    elif verb == "cancel":
        stop(project, item_id, f"cancelled by {event.get('user')}")    # a working agent stops once it sees it lost the item
    elif verb == "approve" and item.get("kind") == "prd":
        approve_plan(project, item)


def queue_issue(project: dict, issue: trackers.Issue, tracker=None) -> None:
    """Put an issue that was just given the trigger label straight on the board, from the
    issue itself. Asking the tracker to list labelled issues right after labelling one often
    misses it (GitHub's lists lag behind writes), which leaves it invisible until a later sync.

    What it waits for is read from the tracker's dependency links, as a sync does, after the
    project's one-time conversion (`_convert_once`, which raises when it is cut short). Raises
    LinksUnread when those links can't be read and the issue isn't an item yet: it is not
    queued, and the next sync, which finds it by its label, tries again."""
    tracker = tracker or trackers.for_project(project)
    pid = project["id"]
    _convert_once(project, tracker)
    before = _store_issue(project, issue, tracker)
    if before is None:
        store.add_event(pid, issue.id, "queued", f"picked up from the tracker: {issue.title}")
        metrics.emit("ItemsQueued", project=pid)
    elif before.get("status") == store.CANCELLED:    # cancelled earlier, handed over again
        requeue(project, issue.id, "handed to the agents again")
    elif before.get("status") == store.DONE:         # finished earlier, reopened for more work
        if store.update_unlocked(pid, issue.id, (store.DONE,), status=store.READY, attempts=0,
                                 removes=("merged", "issue_closed", "pr_number", "pr_url", "rework_exhausted")):
            store.add_event(pid, issue.id, "queued", "reopened and handed to the agents again")


def release_plan(project: dict, prd_item: dict, only: list | None = None) -> dict:
    """Release a PRD's proposed sub-tasks to the agents: give each the trigger label and queue
    it. `only` (issue ids) releases part of the plan; the rest stay proposed and can be released
    later. Returns {"released": [issue ids], "failed": {issue id: why}}.

    A sub-task counts as released only once the tracker shows the label on the issue itself and
    the item is on the board. Nothing here depends on the tracker's list of labelled issues.

    A sub-task the planner could not link to an issue it waits for (`plan_unlinked` on the PRD:
    issue id -> why) is neither labelled nor queued: nothing in the tracker would hold it back.
    It is returned in `failed` with that reason, for a person to link and label in the tracker."""
    tracker = trackers.for_project(project)
    label = project_setting(project, "trigger_label")
    created = prd_item.get("plan_issues") or {}
    unlinked = {str(i): why for i, why in (prd_item.get("plan_unlinked") or {}).items()}
    wanted = None if only is None else {str(x) for x in only}
    released, failed = [], {}
    for issue_id in (str(i) for i in created.values() if wanted is None or str(i) in wanted):
        if issue_id in unlinked:
            failed[issue_id] = f"{unlinked[issue_id]}; link it in the tracker to the issues it waits for, then add the '{label}' label there"
            continue
        board.reflect(project, issue_id, label, previous=(board.PROPOSED,), tracker=tracker)
        try:
            issue = tracker.get_issue(issue_id)
            if issue is not None and issue.open and label not in issue.labels:
                tracker.add_label(issue_id, label)       # `reflect` only logs a refusal: ask again, and hear the answer
                issue = tracker.get_issue(issue_id)
            if issue is None:
                failed[issue_id] = "the tracker has no such issue"
            elif not issue.open:
                failed[issue_id] = "the issue is closed"
            elif label not in issue.labels:
                failed[issue_id] = f"the tracker didn't keep the '{label}' label"
            else:
                queue_issue(project, issue, tracker)
                released.append(issue_id)
        except LinksUnread as exc:
            failed[issue_id] = f"{exc}; it has the '{label}' label, and the next sync queues it once they can be read"
        except Exception as exc:  # noqa: BLE001 - one sub-task's trouble doesn't hold back the others
            failed[issue_id] = f"{type(exc).__name__}: {exc}"
    if released:
        store.add_event(project["id"], prd_item["item_id"], "approved",
                        f"{len(released)} of {len(created)} sub-tasks released to agents" if len(released) < len(created)
                        else f"{len(created)} sub-tasks released to agents")
    if failed:
        store.add_event(project["id"], prd_item["item_id"], "release_failed",
                        f"{len(failed)} sub-task{'s' if len(failed) > 1 else ''} not released: "
                        + "; ".join(f"{tracker.ref(i)} ({why})" for i, why in failed.items()))
    return {"released": released, "failed": failed}


def approve_plan(project: dict, prd_item: dict, only: list | None = None) -> int:
    """`release_plan`, for callers that only want to know how many sub-tasks were released."""
    return len(release_plan(project, prd_item, only)["released"])


def finish_plans(project: dict, tracker=None) -> int:
    """Mark each planned PRD done once the work it was planned into is, and close its issue.
    A plan is finished when every sub-task is: a factory item that is DONE, or an issue that
    was never released to the agents and has been closed in the tracker. One with a sub-task
    still proposed, queued, in review, failed or taken back to the backlog stays PLANNED.
    Returns how many PRDs were finished."""
    pid = project["id"]
    items = store.list_items(pid)
    status = {i["item_id"]: i["status"] for i in items}
    finished = 0
    for prd in items:
        subs = [str(s) for s in (prd.get("plan_issues") or {}).values()]
        if prd["status"] != store.PLANNED or not subs or any(status.get(s, store.DONE) != store.DONE for s in subs):
            continue
        try:
            tracker = tracker or trackers.for_project(project)
            for sub in (s for s in subs if s not in status):      # never released: the tracker knows
                issue = tracker.get_issue(sub)
                if issue is not None and issue.open:
                    break
            else:
                sub = None
        except Exception as exc:  # noqa: BLE001 - look again on the next sync
            print(f"plan {pid}/{prd['item_id']} not checked: {exc}")
            continue
        if sub is not None or not store.update_unlocked(pid, prd["item_id"], (store.PLANNED,), status=store.DONE):
            continue
        finished += 1
        store.add_event(pid, prd["item_id"], "done", f"all {len(subs)} sub-tasks are finished")
        metrics.emit("ItemsDone", project=pid)
        try:
            if tracker.can_close:
                issue = tracker.get_issue(prd["item_id"])
                if issue is not None and issue.open:
                    tracker.close_issue(prd["item_id"], completed=True)
                    tracker.comment(prd["item_id"], "Closed: every sub-task planned from this is finished ("
                                    + ", ".join(tracker.ref(s) for s in subs) + ").")
                # Only now: while the issue is open, its "planned" label keeps it out of the backlog.
                board.reflect(project, prd["item_id"], None, tracker=tracker)
                store.update_unlocked(pid, prd["item_id"], (store.DONE,), issue_closed=True)
        except Exception as exc:  # noqa: BLE001 - the item is already done
            print(f"issue {pid}/{prd['item_id']} not closed after its plan finished: {exc}")
    return finished


def close_merged_issue(project: dict, item_id: str, pr_number: int) -> None:
    """Close the issue of a merged pull request. GitHub only does this itself when the
    issue is in the same repo and the merge went into the default branch; with a separate
    issues repo or another base branch the issue would stay open and look unstarted.
    Best effort: `issue_closed` records that the tracker agreed, so a still-open issue
    can be told apart from one a person reopened later."""
    pid = project["id"]
    try:
        tracker = trackers.for_project(project)
        if not tracker.can_close:
            return
        issue = tracker.get_issue(item_id)
        if issue is not None and issue.open:
            tracker.close_issue(item_id, completed=True)
            tracker.comment(item_id, f"Closed: pull request #{pr_number} was merged.")
        store.update_unlocked(pid, item_id, (store.DONE,), issue_closed=True)
    except Exception as exc:  # noqa: BLE001 - the item is already done; the board hides the issue either way
        print(f"issue {pid}/{item_id} not closed after merge: {exc}")


def process_event(project: dict, event: dict) -> dict | None:
    """Act on one normalized webhook event (see trackers.github.normalize_webhook). Returns an
    event to process again after PR_READY_DELAY seconds, or None."""
    pid, kind = project["id"], event.get("kind")
    if kind == "pr_ready":
        return pr_ready(project, event)
    if kind == "issue_changed":
        sync_project(project)
    elif kind == "command":
        _command(project, event)
    elif kind == "pr_closed":
        item = store.item_for_pr(pid, event["pr_number"])
        if not item:
            return
        if event.get("merged"):
            # CANCELLED too: someone moved the item back to the backlog and then merged its pull
            # request anyway. The work landed, so it is done, not lost.
            if store.update_unlocked(pid, item["item_id"], (store.IN_REVIEW, store.READY, store.FAILED, store.CANCELLED),
                                     status=store.DONE, merged=True,
                                     removes=("rework", "pending_pr", "conflicted", "conflict_key", "conflict_sent", "automerge", "issue_closed",
                                              board.BLOCKED_MARK, *_UNLABEL)):
                store.add_event(pid, item["item_id"], "done", f"pull request #{event['pr_number']} merged")
                metrics.emit("ItemsDone", project=pid)
                board.reflect(project, item["item_id"], None)
                close_merged_issue(project, item["item_id"], event["pr_number"])
                finish_plans(project)      # it may have been the last sub-task of a PRD
        elif store.update_unlocked(pid, item["item_id"], (store.IN_REVIEW,), status=store.CANCELLED, removes=("automerge",)):
            store.add_event(pid, item["item_id"], "cancelled", f"pull request #{event['pr_number']} closed without merging")
            board.reflect(project, item["item_id"], None)
    elif kind == "review":
        item = store.item_for_pr(pid, event["pr_number"])
        if item and item["status"] == store.IN_REVIEW:
            feedback = code_host(project).review_feedback(event["pr_number"], event.get("review_id"))
            rework(project, item, f"review by {event.get('user')}", feedback or "Changes were requested without comments.")
    elif kind == "ci_failed":
        for number in event.get("pr_numbers", []):
            item = store.item_for_pr(pid, number)
            if item and item["status"] == store.IN_REVIEW:
                feedback = code_host(project).failed_checks(event["sha"]) if event.get("sha") else ""
                rework(project, item, "CI failure", feedback or "CI failed on the pull request; see its checks.")
