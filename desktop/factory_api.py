"""The desktop app's window onto the software factory.

`FactoryApi` is mixed into `desktop.app.Api`; every public method is callable
from the UI as `pywebview.api.factory_*`. Like `cloudagent factory ...`, these
talk to the factory's DynamoDB table directly with your AWS credentials; the
table and bucket names come from the CloudFormation stack deploy/deploy.sh
created.

Nothing here imports pywebview, so it can be tested without a window.
"""

import base64
import calendar
import json
import os
import re
import shlex
import sys
import threading
import time
from decimal import Decimal
from urllib.parse import quote

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from factory import board, config, filing, http, secrets, store, sync, target, trackers
from factory.config import DEFAULTS, project_setting, token_budget
from factory.trackers.github import API as GITHUB_API
from factory.trackers.github import GitHub, repo_from_url

WEBHOOK_EVENTS = ["issues", "issue_dependencies", "issue_comment", "pull_request", "pull_request_review", "check_suite"]
# How long the app waits for the two things behind the Factory view's connection check: CloudFormation's stack lookup
# (`_factory`) and the factory's table (store.table, through store.CLIENT_CONFIG). boto's own limits are 60 seconds to
# connect, 60 to read and several attempts, which is minutes before a laptop without internet is told so.
# factory_overview stops at the first request that fails, so the worst case is one request's:
#   nothing can be connected to:  3 + backoff + 3 = 7 seconds at most
#   connected, and no answer:     5 + backoff + 5 = 11 seconds at most
# The backoff before the one retry is random: under 1 second, and under 0.05 where botocore's "standard" mode is the
# default. A connection that is refused, or a network that is down, fails at once and takes the backoff alone.
# Not counted, because no Config reaches them: the name lookup (DNS) and reading the credentials.
AWS_LIMITS = Config(connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 2})
STACK_CACHE_SECONDS = 300
MAX_ARTIFACT_BYTES = 600_000
ACTIVITY_ITEMS = 12        # items whose history feeds a project's Activity tab
DONE_ON_BOARD = 5          # finished items kept on the board, newest first; "See all" lists the rest
CONFLICT_RECHECK_SECONDS = 20   # how often GitHub is asked whether a pull request flagged as conflicting still is
CLOSED_LAG_SECONDS = 30    # how long a tracker's issue list may still show an issue this app just closed
BACKLOG_CACHE_SECONDS = 20 # the board polls every few seconds; the tracker's API shouldn't be
BACKLOG_ALL_CACHE_SECONDS = 120   # the whole backlog ("See all") can take many requests to the tracker: reread it less often

MAX_RELATED_REPOS = 8
# Where a repo names the other repos it belongs with.
_REFERENCE_FILES = (".gitmodules", "package.json", "requirements.txt", "pyproject.toml", "go.mod", "Cargo.toml",
                    "docker-compose.yml", "docker-compose.yaml", "README.md", ".github/workflows/ci.yml")
_GITHUB_REF = re.compile(r"github\.com[/:]([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9._-]+)")
_PROJECT_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
_REPO_URL = re.compile(r"^https://github\.com/[^/\s]+/[^/\s]+?(\.git)?/?$")
_REPO_NAME = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
# Limits a project can override, with the range the form accepts.
_LIMITS = {
    "max_agents": (1, 20), "max_attempts": (1, 10), "max_fix_iterations": (0, 20), "max_review_rounds": (0, 10),
    "max_rework_rounds": (0, 10), "max_tokens": (100_000, 50_000_000),
    "monthly_token_budget": (1, 10_000_000_000),
}
# Limits that can also be switched off: the form sends null (or leaves the field empty) for "no limit".
_OPTIONAL_LIMITS = ("monthly_token_budget",)
MAX_INSTRUCTIONS = 8000
MAX_IMAGE_BYTES = 4_000_000
REVIEW_FILES = 300          # GitHub lists at most this many files of a pull request


def _ts(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


# (item, by_id, base_branch): every dependency that isn't finished, an item of the factory's or not. A finished one
# merged into another branch than the item targets is among them; `store.landed_elsewhere` says which branch that was.
_blocked_by = store.unfinished_deps


def _dep_view(dep: str, item: dict, by_id: dict, landed_on: str | None = None) -> dict:
    """One row of an item's dependencies. One the factory has an item for carries that item's
    `status`. One it has none for (`status` None) is described by what the tracker said about
    its issue at the last sync, `deps_info`: `open` is True or False, or None when the item
    hasn't been synced since that was first stored. `landed_on` is the branch a finished
    dependency was merged into while the item still waits for that work to reach its own: the
    row carries it then, and has no such key otherwise."""
    other, info = by_id.get(dep), (item.get("deps_info") or {}).get(dep) or {}
    if other:
        row = {"item_id": dep, "title": other.get("title"), "status": other.get("status"), "url": other.get("url") or "", "open": None}
        return {**row, "landed_on": landed_on} if landed_on is not None else row
    return {"item_id": dep, "title": info.get("title") or "", "status": None, "url": info.get("url") or "", "open": info.get("open")}


def _aws_message(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        return f"{error.get('Code', 'AWS error')}: {error.get('Message', '')}".strip(": ")
    return str(exc) or type(exc).__name__


def _locked(method):
    """An action, something that changes the factory: one runs at a time, start to finish, so two never
    interleave and the second of a double submit sees what the first one did. Not for a method that
    only reads: it would wait for every tracker and code-host request of a running action."""
    def wrapper(self, *args, **kwargs):
        with self._factory_lock:
            return method(self, *args, **kwargs)
    wrapper.__name__, wrapper.__doc__ = method.__name__, method.__doc__
    return wrapper


class FactoryApi:
    # Each call from the UI runs on its own thread. Two locks, taken in this order when both are:
    #   _factory_lock        one action at a time (`_locked`). Held for the whole action, tracker and code-host requests
    #                        included, so nothing that only reads takes it: the board and the panels load while an action runs.
    #   _factory_state_lock  what this process remembers between calls: the caches below, and where the factory package
    #                        points (config.REGION, TABLE_NAME, BUCKET_NAME and the store's handles, set by `_factory` and
    #                        by setup_api.apply_aws). Held for a few statements, never while a request is out.
    # The table itself needs neither: every thread has its own handle (store.table), and a read made during an action
    # sees an item before or after one of its writes, as it does when a Lambda writes.
    _factory_lock = threading.RLock()
    _factory_state_lock = threading.Lock()
    _factory_switches = 0     # times the account or region was changed (apply_aws): an answer asked for before one is not used after it
    _factory_stack: tuple[float, str, dict] | None = None   # (expires, cache key, outputs)
    _factory_backlogs: dict[str, dict[bool, tuple[float, dict]]] = {}   # project id -> {the whole backlog?: (expires, backlog)}
    _factory_conflict_checks: dict[tuple[str, str], float] = {}   # (project id, item id) -> when GitHub may be asked again
    # Issues closed from here moments ago: (project id, issue id) -> until when the tracker's list isn't trusted about them.
    # A tracker's list of open issues lags its own writes by a few seconds, so a just-closed issue is still in it.
    _factory_closed: dict[tuple[str, str], float] = {}

    # ---- connection --------------------------------------------------------

    def _factory_config(self) -> tuple[str, str]:
        config_ = self._config() if hasattr(self, "_config") else {}
        return (config_.get("region") or os.environ.get("AWS_REGION", "us-west-2"),
                config_.get("factory_stack") or os.environ.get("FACTORY_STACK", "cloudagent-factory"))

    def _factory(self) -> dict:
        """Point the factory package at the deployed stack; returns its outputs."""
        region, stack_name = self._factory_config()
        key = f"{region}/{stack_name}"
        with self._factory_state_lock:
            if store.CLIENT_CONFIG is not AWS_LIMITS:     # before this process's first table handle, and it stays: a handle
                store.CLIENT_CONFIG = AWS_LIMITS          # made after an account or region switch has the limits as well
                store.reset()
            cached, switches = FactoryApi._factory_stack, FactoryApi._factory_switches
        if cached and cached[1] == key and cached[0] > time.time():
            return cached[2]
        try:    # no lock while AWS answers: everything else the app shows would wait for it
            stack = boto3.client("cloudformation", region_name=region, config=AWS_LIMITS).describe_stacks(StackName=stack_name)["Stacks"][0]
        except ClientError as exc:
            if "does not exist" in str(exc):
                raise RuntimeError(f"The factory isn't deployed in {region} yet (no '{stack_name}' stack). "
                                   "Open setup to deploy it, or run ./deploy/deploy.sh.") from None
            raise RuntimeError(f"Couldn't reach the factory stack: {_aws_message(exc)}") from None
        except BotoCoreError as exc:
            raise RuntimeError(f"Couldn't reach AWS: {exc}") from None
        outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
        if "TableName" not in outputs:
            raise RuntimeError(f"The '{stack_name}' stack is still deploying ({stack.get('StackStatus')}).")
        token_secret = next((p["ParameterValue"] for p in stack.get("Parameters", [])
                             if p["ParameterKey"] == "GitHubTokenSecretId"), None)
        with self._factory_state_lock:
            if FactoryApi._factory_switches == switches:
                os.environ.setdefault("GITHUB_TOKEN_SECRET_ID", token_secret or "cloudagent/github-token")
                moved = (config.TABLE_NAME, config.REGION) != (outputs["TableName"], region)
                config.REGION, config.TABLE_NAME, config.BUCKET_NAME = region, outputs["TableName"], outputs.get("BucketName", "")
                if moved:
                    store.reset()     # after the new values are in place, so no thread's next handle is made from the old ones
                FactoryApi._factory_stack = (time.time() + STACK_CACHE_SECONDS, key, outputs)
                return outputs
        return self._factory()        # the account or region was switched while AWS answered: that was the previous one's stack

    def _factory_bucket(self) -> tuple:
        """An S3 client for the factory's region and the name of its bucket ("" when it has none),
        read together so that an account switch can't pair one account's region with another's bucket."""
        with self._factory_state_lock:
            region, bucket = config.REGION, config.BUCKET_NAME
        return boto3.client("s3", region_name=region), bucket

    @classmethod
    def _backlog_changed(cls, project_id: str) -> None:
        """An action changed which of a project's issues are backlog: drop what was cached. A backlog
        being read from the tracker right now is from before the change, and is not cached either
        (see factory_backlog)."""
        with cls._factory_state_lock:
            cls._factory_backlogs.pop(project_id, None)

    def _factory_project(self, project_id: str) -> dict:
        project = store.get_project(project_id)
        if not project:
            raise KeyError(f"There's no project named '{project_id}'.")
        return project

    # ---- reading -----------------------------------------------------------

    @staticmethod
    def _project_view(project: dict, items: list[dict] | None = None) -> dict:
        tracker = project.get("tracker") or {}
        view = {
            "id": project["id"], "repo_url": project.get("repo_url", ""), "tracker": tracker,
            "tracker_type": tracker.get("type", "github"), "last_synced": project.get("last_synced"),
            "model_id": project.get("model_id") or "", "checks": project.get("checks") or [],
            "setup": project.get("setup") or [], "related_repos": project.get("related_repos") or [],
            "instructions": project.get("instructions") or "",
            # The GitHub account this project is connected through; "" is the deployment's default one.
            "github_account": (project.get("github_secret_id") or "").rpartition("/")[2],
            "has_backlog": tracker.get("type", "github") in ("github", "jira", "linear"),   # trackers that can list and close
            # Can this kind of tracker link an issue to the ones it waits for? Read off the adapter's class: nothing is asked.
            "can_depend": bool(getattr(trackers.TRACKERS.get(tracker.get("type", "github")), "can_depend", False)),
            "price_in": float(project.get("price_in") or 0), "price_out": float(project.get("price_out") or 0),
            **{key: project_setting(project, key) for key in (
                "base_branch", "trigger_label", "prd_label", "auto_approve_plans", "review", "approve_before_pr",
                "resolve_conflicts", "auto_merge", "cache_dependencies", "paused", *_LIMITS)},
            "monthly_token_budget": token_budget(project),      # None: no limit
        }
        if items is not None:
            view["counts"] = {status: sum(1 for i in items if i["status"] == status) for status in store.ALL_STATUSES}
            view["busy"] = store.busy_slots(project["id"])
            view["usage"] = store.get_usage(project["id"])
            spent = view["usage"]["input_tokens"] + view["usage"]["output_tokens"]
            view["over_budget"] = view["monthly_token_budget"] is not None and spent >= view["monthly_token_budget"]
        return view

    @staticmethod
    def _needs(project_id: str, items: list[dict]) -> list[dict]:
        """What in a project is waiting for a person, most recent first."""
        known, needs = {i["item_id"] for i in items}, []

        def add(item, kind, text):
            needs.append({"project": project_id, "item_id": item["item_id"], "title": item.get("title") or "", "kind": kind,
                          "text": text, "pr_number": item.get("pr_number"), "at": _ts(item.get("updated_at"))})
        for item in items:
            status = item["status"]
            if status == store.FAILED:
                add(item, "failed", (item.get("error") or "Failed and needs a person")[:160])
            elif status == store.PLANNED:
                waiting = [i for i in (item.get("plan_issues") or {}).values() if str(i) not in known]
                if waiting:
                    add(item, "plan", f"Approve the plan: {len(waiting)} sub-task{'s' if len(waiting) != 1 else ''} waiting")
            elif status == store.IN_REVIEW and item.get("pending_pr") and not item.get("pr_number"):
                add(item, "approve", "Review the diff and open the pull request")
            elif status == store.IN_REVIEW and item.get("conflicted"):
                add(item, "conflict", f"Pull request #{item.get('pr_number')} has a merge conflict the agents couldn't resolve")
            elif status == store.IN_REVIEW and item.get("pr_number"):
                add(item, "review", f"Review and merge pull request #{item['pr_number']}")
        return needs

    @staticmethod
    def _refresh_conflicts(project: dict, items: list[dict]) -> list[dict]:
        """Items flagged as conflicting are checked against GitHub as they are shown, a few times a minute at most,
        so "merge conflict" doesn't stay on a pull request that an agent has already brought up to date."""
        now, changed = time.time(), False
        for item in items:
            if not (item.get("conflicted") and item.get("pr_number") and item["status"] == store.IN_REVIEW):
                continue
            key = (project["id"], item["item_id"])
            with FactoryApi._factory_state_lock:     # looked up and claimed in one step: of two views loading at once, one asks GitHub
                if FactoryApi._factory_conflict_checks.get(key, 0) > now:
                    continue
                FactoryApi._factory_conflict_checks[key] = now + CONFLICT_RECHECK_SECONDS
            try:
                changed = sync.recheck_conflict(project, item) or changed
            except Exception:  # noqa: BLE001 - GitHub not answering leaves the flag as the last sync set it
                pass
        return store.list_items(project["id"]) if changed else items

    @staticmethod
    def _item_view(item: dict, by_id: dict | None = None, full: bool = False, base: str = "") -> dict:
        """What the app shows of an item. With `by_id`, the project's items by id, a READY item says
        what it waits for; `base` is then the project's base branch, the target of an item without
        a `target_branch`."""
        view = {key: item.get(key) for key in (
            "item_id", "title", "kind", "status", "phase", "attempts", "url", "pr_url", "pr_number", "branch", "deps",
            "priority", "labels", "rework_count", "rework_exhausted", "tokens", "fence", "lock_owner", "lock_expires",
            # The branch a `base:<branch>` label points the item at, and why a bad one keeps it from starting.
            "target_branch", "target_error")}
        view["kind"] = view["kind"] or "task"
        view["merged"] = bool(item.get("merged"))    # how a DONE item finished, for store.item_state
        # Finished by an agent, branch pushed, waiting for a person to open the pull request.
        view["awaiting_approval"] = bool(item.get("pending_pr")) and item["status"] == store.IN_REVIEW and not item.get("pr_number")
        view["conflicted"] = bool(item.get("conflicted")) and item["status"] not in (store.DONE, store.CANCELLED)
        # Someone chose "Merge all": it merges as soon as it can, after an agent resolves any conflict.
        view["automerge"] = bool(item.get("automerge")) and item["status"] not in (store.DONE, store.CANCELLED)
        # Pull requests in related repositories that go with this one (or will, once it is approved).
        view["linked_prs"] = item.get("linked_prs") or [
            {"repo": l.get("repo"), "branch": l.get("branch"), "number": None, "url": "", "error": ""}
            for l in (item.get("pending_pr") or {}).get("linked") or []]
        view["attempts"] = view["attempts"] or 0
        view["deps"] = view["deps"] or []
        view["error"] = (item.get("error") or "")[: None if full else 240]
        view["plan_issues"] = list((item.get("plan_issues") or {}).values())
        waits = by_id is not None and item["status"] == store.READY
        view["blocked_by"] = _blocked_by(item, by_id, base) if waits else []
        # Those of `blocked_by` that are finished, but merged into another branch than this item targets: id -> that branch.
        view["blocked_on"] = store.landed_elsewhere(item, by_id, base) if waits else {}
        for key in ("created_at", "updated_at", "claimed_at"):
            view[key] = _ts(item.get(key))
        if full:
            view["body"] = item.get("body") or ""
            rework = item.get("rework") or {}
            view["rework"] = {"source": rework.get("source"), "feedback": rework.get("feedback")} if rework else None
        return view

    def factory_overview(self) -> dict:
        """Everything the Factory home needs: is it deployed, is it paused,
        and each project's queue at a glance."""
        try:
            outputs = self._factory()
            paused = bool(store.get_settings().get("paused"))
            projects, working, needs = [], [], []
            for project in store.list_projects():
                items = self._refresh_conflicts(project, store.list_items(project["id"]))   # Home and the notifications read these
                # Projects connected before created_at was recorded are placed by their first item.
                created = project.get("created_at") or min((i["created_at"] for i in items if i.get("created_at")),
                                                           default=project.get("updated_at") or "")
                projects.append({**self._project_view(project, items), "created_at": created})
                needs += self._needs(project["id"], items)
                working += [{"project": project["id"], **self._item_view(i)} for i in items if i["status"] in store.ACTIVE]
        except (RuntimeError, ClientError, BotoCoreError) as exc:
            return {"connected": False, "error": _aws_message(exc), "projects": [], "working": [], "needs": []}
        region, stack = self._factory_config()
        return {
            "connected": True, "paused": paused, "projects": sorted(sorted(projects, key=lambda p: p["id"]), key=lambda p: p["created_at"], reverse=True),   # newest first
            "working": sorted(working, key=lambda i: i.get("claimed_at") or 0),
            "needs": sorted(needs, key=lambda n: n["at"] or 0, reverse=True),
            "webhook_base": outputs.get("WebhookUrl", ""), "dashboard_url": outputs.get("DashboardUrl", ""),
            "region": region, "stack": stack, "defaults": {k: DEFAULTS[k] for k in ("base_branch", "trigger_label", *_LIMITS)},
        }

    def factory_board(self, project_id: str) -> dict:
        self._factory()
        project = self._factory_project(project_id)
        items = self._refresh_conflicts(project, store.list_items(project_id))
        by_id = {i["item_id"]: i for i in items}
        views = [self._item_view(i, by_id, base=project_setting(project, "base_branch")) for i in items]
        view = self._project_view(project, items)
        finished = self._finished(view, views)
        drop = {v["item_id"] for v in finished[DONE_ON_BOARD:]}
        return {
            "project": view,
            "items": [v for v in views if v["item_id"] not in drop],
            "hidden_done": len(drop),
        }

    @staticmethod
    def _finished(project_view: dict, views: list[dict]) -> list[dict]:
        """What belongs in the board's Done column, newest first: merged work, and
        cancelled items unless the tracker lists a backlog (there the issue is back
        in the Backlog column instead)."""
        statuses = (store.DONE,) if project_view["has_backlog"] else (store.DONE, store.CANCELLED)
        return sorted((v for v in views if v["status"] in statuses), key=lambda v: v["updated_at"] or 0, reverse=True)

    def factory_done(self, project_id: str) -> list[dict]:
        """Every finished item of a project, newest first: the board's Done column
        without its cap, for the "See all" view."""
        self._factory()
        project = self._factory_project(project_id)
        views = [self._item_view(i) for i in store.list_items(project_id)]
        return self._finished(self._project_view(project), views)

    @staticmethod
    def _event_view(event: dict) -> dict:
        return {"kind": event.get("kind", ""), "message": event.get("message", ""), "data": event.get("data") or None,
                "at": _ts(event.get("at")), "key": event.get("sk", "")}

    def factory_item(self, project_id: str, item_id: str) -> dict:
        """One item with its history and the artifacts its runs left behind."""
        self._factory()
        if not store.get_item(project_id, item_id):
            raise KeyError(f"There's no item '{item_id}' in '{project_id}'.")
        project = self._factory_project(project_id)
        by_id = {i["item_id"]: i for i in self._refresh_conflicts(project, store.list_items(project_id))}
        item = by_id.get(str(item_id)) or store.get_item(project_id, item_id)
        view = self._item_view(item, by_id, full=True, base=project_setting(project, "base_branch"))
        view["deps_detail"] = [_dep_view(d, item, by_id, view["blocked_on"].get(d)) for d in view["deps"]]
        view["plan_detail"] = [{"item_id": d, "title": by_id.get(d, {}).get("title"), "status": by_id.get(d, {}).get("status")}
                               for d in view["plan_issues"]]
        # The plan as the planner wrote it, each task with the issue it became, in an order that respects dependencies.
        issues = item.get("plan_issues") or {}
        # The planner's own text goes along for a task that has no issue to read it from yet.
        view["plan"] = [{"key": t.get("key"), "title": t.get("title") or "", "size": t.get("size") or "",
                         "depends_on": [d for d in t.get("depends_on") or [] if d in issues or any(x.get("key") == d for x in item.get("plan") or [])],
                         "issue_id": issues.get(t.get("key")), "status": by_id.get(str(issues.get(t.get("key"))), {}).get("status"),
                         "description": t.get("description") or "", "acceptance_criteria": list(t.get("acceptance_criteria") or []),
                         "files": list(t.get("files") or [])}
                        for t in item.get("plan") or []]
        view["events"] = [self._event_view(e) for e in store.list_events(project_id, item_id)]
        view["artifacts"] = self._artifacts(project_id, item_id)
        return view

    def factory_issue(self, project_id: str, issue_id: str) -> dict:
        """One issue as the tracker has it right now, whether or not it is an item
        here: what a proposed sub-task says, which is what its agent will be given
        once it is released. Reads only."""
        self._factory()
        project = self._factory_project(project_id)
        issue = trackers.for_project(project).get_issue(str(issue_id))
        if issue is None:
            raise KeyError(f"The tracker has no issue '{issue_id}'.")
        return {"title": issue.title or "", "body": issue.body or "", "url": issue.url or "",
                "labels": list(issue.labels or []), "open": bool(issue.open), "pull_request": bool(issue.pull_request)}

    def _artifacts(self, project_id: str, item_id: str) -> list[dict]:
        s3, bucket = self._factory_bucket()
        if not bucket:
            return []
        prefix = f"runs/{project_id}/{item_id}/"
        try:
            listing = s3.list_objects_v2(Bucket=bucket, Prefix=prefix)
        except (ClientError, BotoCoreError):
            return []
        found = []
        for obj in listing.get("Contents", []):
            attempt, _, name = obj["Key"][len(prefix):].partition("/")
            if name and name != "live.json":
                found.append({"key": obj["Key"], "name": name, "attempt": attempt.replace("attempt-", ""),
                              "size": obj["Size"], "modified": obj["LastModified"].timestamp(),
                              "image": name.endswith((".jpg", ".png"))})
        return sorted(found, key=lambda a: (a["attempt"], a["name"]))

    def factory_artifact(self, project_id: str, item_id: str, key: str) -> dict:
        """The text of one artifact (transcript, context pack, check output, patch)."""
        self._factory()
        if not key.startswith(f"runs/{project_id}/{item_id}/") or ".." in key:
            raise ValueError("That artifact doesn't belong to this item.")
        s3, bucket = self._factory_bucket()
        response = s3.get_object(Bucket=bucket, Key=key, Range=f"bytes=0-{MAX_ARTIFACT_BYTES - 1}")
        text = response["Body"].read().decode("utf-8", "replace")
        total = int(response.get("ContentRange", "/0").rsplit("/", 1)[-1] or 0) or len(text)
        truncated = total > MAX_ARTIFACT_BYTES
        if key.endswith(".json") and not truncated:
            try:
                text = json.dumps(json.loads(text), indent=2)
            except ValueError:
                pass
        return {"name": key.rsplit("/", 1)[-1], "text": text, "truncated": truncated, "size": total}

    def factory_checks(self, project_id: str, item_id: str) -> dict:
        """The factory's own checks from the item's last run: what each one ran, how it ended and what it printed,
        and the same for the run before the agent changed anything when that is why a failure wasn't held against it."""
        self._factory()
        events = store.list_events(project_id, item_id)
        ran = next((e for e in reversed(events) if e.get("kind") == "checks" and (e.get("data") or {}).get("checks")), None)
        if not ran:
            return {"checks": [], "at": None, "message": ""}
        # By time, not position: events from the same second aren't stored in the order they happened.
        before = next((e for e in reversed(events) if e.get("kind") == "baseline" and (e.get("data") or {}).get("checks")
                       and str(e.get("at") or "") <= str(ran.get("at") or "")), None)
        before_rows = {c.get("name"): c for c in (before or {}).get("data", {}).get("checks", [])}

        def failed(check: dict) -> bool:
            return not check.get("passed") and check.get("exit_code") != 127

        # The output is in the newest attempt's artifacts; the history only has the summary.
        newest: dict[str, str] = {}
        attempts = [a for a in self._artifacts(project_id, item_id) if a["name"] in ("checks.json", "checks-before.json")]
        for name in ("checks.json", "checks-before.json"):
            mine = sorted((a for a in attempts if a["name"] == name), key=lambda a: int(a["attempt"]) if a["attempt"].isdigit() else -1)
            if mine:
                newest[name] = mine[-1]["key"]

        def output(name: str) -> dict:
            if name not in newest:
                return {}
            try:
                s3, bucket = self._factory_bucket()
                body = s3.get_object(Bucket=bucket, Key=newest[name])["Body"].read()
                return {c.get("name"): c for c in json.loads(body)}
            except (ClientError, BotoCoreError, ValueError):
                return {}

        after_out, before_out = output("checks.json"), output("checks-before.json")
        rows = []
        for check in ran["data"]["checks"]:
            name = check.get("name")
            was = before_rows.get(name)
            excused = check.get("already_failing") if "already_failing" in check else bool(failed(check) and was and failed(was))
            state = ("passed" if check.get("passed") else "not_installed" if check.get("exit_code") == 127
                     else "already_failing" if excused else "timed_out" if check.get("timed_out") else "failed")
            row = {"name": name, "command": check.get("command", ""), "state": state, "exit_code": check.get("exit_code"),
                   "seconds": float(check.get("seconds") or 0), "has_output": name in after_out,
                   "stdout": (after_out.get(name) or {}).get("stdout", ""), "stderr": (after_out.get(name) or {}).get("stderr", ""), "before": None}
            if excused and was:
                row["before"] = {"exit_code": was.get("exit_code"), "seconds": float(was.get("seconds") or 0), "has_output": name in before_out,
                                 "stdout": (before_out.get(name) or {}).get("stdout", ""), "stderr": (before_out.get(name) or {}).get("stderr", "")}
            rows.append(store._plain(row))
        return {"checks": rows, "at": _ts(ran.get("at")), "message": ran.get("message", "")}

    def factory_screenshot(self, project_id: str, item_id: str, key: str) -> dict:
        """One screenshot the agent took of the running app, as a data URL."""
        self._factory()
        if not key.startswith(f"runs/{project_id}/{item_id}/") or ".." in key or not key.endswith((".jpg", ".png")):
            raise ValueError("That isn't a screenshot of this item.")
        s3, bucket = self._factory_bucket()
        response = s3.get_object(Bucket=bucket, Key=key)
        if response["ContentLength"] > MAX_IMAGE_BYTES:
            raise ValueError("That screenshot is too large to show.")
        kind = "png" if key.endswith(".png") else "jpeg"
        meta = response.get("Metadata") or {}
        return {"data": f"data:image/{kind};base64,{base64.b64encode(response['Body'].read()).decode()}",
                "page": meta.get("page", ""), "size": meta.get("size", "")}

    def factory_live(self, project_id: str, item_id: str) -> dict:
        """What the agent working an item has done in the last minutes."""
        self._factory()
        item = store.get_item(project_id, item_id)
        s3, bucket = self._factory_bucket()
        if not item or item["status"] not in store.ACTIVE or not bucket:
            return {"steps": [], "at": None}
        key = f"runs/{project_id}/{item_id}/attempt-{item.get('fence')}/live.json"
        try:
            body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
            live = json.loads(body)
        except (ClientError, BotoCoreError, ValueError):   # nothing saved yet: the sandbox is still starting
            return {"steps": [], "at": None}
        return {"steps": live.get("steps") or [], "at": live.get("at"), "tokens": live.get("tokens") or 0,
                "active_at": live.get("active_at"), "budget": live.get("budget") or 0, "calls": live.get("calls") or 0}

    # ---- reviewing and merging ----------------------------------------------

    @staticmethod
    def _diff_text(files: list[dict]) -> str:
        """GitHub's per-file patches, joined back into one unified diff."""
        out = []
        for f in files:
            name, old = f.get("filename") or "", f.get("previous_filename") or f.get("filename") or ""
            out.append(f"diff --git a/{old} b/{name}")
            status = f.get("status")
            if status == "added":
                out.append("new file mode 100644")
            elif status == "removed":
                out.append("deleted file mode 100644")
            elif status == "renamed":
                out += [f"rename from {old}", f"rename to {name}"]
            out.append(f["patch"] if f.get("patch") else ("" if status == "renamed" else f"Binary files a/{old} and b/{name} differ"))
        return "\n".join(out)

    def factory_review(self, project_id: str, item_id: str) -> dict:
        """Everything needed to review an item's work in the app: the diff as GitHub
        has it now, whether it merges, and the state of its CI checks."""
        self._factory()
        project = self._factory_project(project_id)
        item = store.get_item(project_id, item_id)
        if not item:
            raise KeyError(f"There's no item '{item_id}' in '{project_id}'.")
        review = {"diff": "", "source": "", "checks": [], "mergeable": None, "merge_state": "", "state": "", "head_sha": "",
                  "truncated": False, "error": "", "pr_number": item.get("pr_number"), "base": target.of(project, item)}
        try:
            host, files, sha = sync.code_host(project), None, ""
            if item.get("pr_number"):
                pr, _ = host.call("GET", f"/pulls/{int(item['pr_number'])}")
                files = host.pages(f"/pulls/{int(item['pr_number'])}/files?per_page=100", limit=REVIEW_FILES)
                sha = (pr.get("head") or {}).get("sha") or ""
                review.update(mergeable=pr.get("mergeable"), merge_state=pr.get("mergeable_state") or "",
                              state="merged" if pr.get("merged") else pr.get("state") or "", base=(pr.get("base") or {}).get("ref") or review["base"],
                              truncated=(pr.get("changed_files") or 0) > len(files), source="pull request")
            elif item.get("branch"):
                compared, _ = host.call("GET", f"/compare/{quote(review['base'], safe='')}...{quote(item['branch'], safe='')}")
                files = compared.get("files") or []
                sha = ((compared.get("commits") or [{}])[-1]).get("sha") or ""
                review.update(source="branch", state="branch")
            if files is not None:
                review.update(diff=self._diff_text(files), head_sha=sha)
            if sha:
                runs, _ = host.call("GET", f"/commits/{sha}/check-runs?per_page=100")
                review["checks"] = [{"name": r.get("name"), "state": r.get("conclusion") or r.get("status") or "", "url": r.get("html_url") or ""}
                                    for r in (runs or {}).get("check_runs", [])]
                combined, _ = host.call("GET", f"/commits/{sha}/status")
                review["checks"] += [{"name": s.get("context"), "state": s.get("state") or "", "url": s.get("target_url") or ""}
                                     for s in (combined or {}).get("statuses", [])]
        except Exception as exc:  # noqa: BLE001 - fall back to the patch the agent's run saved
            review["error"] = str(exc)[:300]
        if not review["diff"]:
            saved = sorted((a for a in self._artifacts(project_id, item_id) if a["name"] == "diff.patch"),
                           key=lambda a: int(a["attempt"] or 0))
            if saved:
                art = self.factory_artifact(project_id, item_id, saved[-1]["key"])
                review.update(diff=art["text"], truncated=art["truncated"], source="the agent's last run")
        return review

    @_locked
    def factory_merge(self, project_id: str, item_id: str, method: str = "squash") -> dict:
        """Merge an item's pull request and mark the item done."""
        self._factory()
        project = self._factory_project(project_id)
        item = store.get_item(project_id, item_id)
        if not item or item["status"] != store.IN_REVIEW or not item.get("pr_number"):
            raise RuntimeError("Only an item with an open pull request can be merged.")
        if method not in ("squash", "merge", "rebase"):
            raise ValueError("Merge with squash, merge or rebase.")
        try:
            number = sync.merge_pull_request(project, item, method, "from the desktop app")
        except sync.MergeRefused as exc:
            raise RuntimeError(str(exc)) from None
        self._backlog_changed(project_id)
        return {"merged": True, "pr_number": number}

    @_locked
    def factory_merge_all(self, project_id: str, method: str = "squash") -> dict:
        """Queue every item in review that has an open pull request to be merged, and
        make a first pass now. A pull request that conflicts (often because the one
        before it just merged) goes back to an agent to resolve, then merges once the
        fix is in review; `factory_merge_queue` and the scheduler keep the queue moving."""
        self._factory()
        project = self._factory_project(project_id)
        if method not in sync.MERGE_METHODS:
            raise ValueError("Merge with squash, merge or rebase.")
        queued = 0
        for item in store.list_items(project_id):
            if item["status"] != store.IN_REVIEW or not item.get("pr_number") or item.get("automerge"):
                continue
            if store.update_unlocked(project_id, item["item_id"], (store.IN_REVIEW,), automerge=method):
                store.add_event(project_id, item["item_id"], "automerge", "queued to merge as soon as it can (Merge all, desktop app)")
                queued += 1
        return {"queued": queued, **self._run_merge_queue(project)}

    @_locked
    def factory_merge_queue(self, project_id: str) -> dict:
        """Make another pass over the project's merge queue (see factory_merge_all)."""
        self._factory()
        return self._run_merge_queue(self._factory_project(project_id))

    @_locked
    def factory_stop_merge_all(self, project_id: str) -> int:
        """Take everything out of the merge queue. Pull requests already merged stay merged;
        one an agent is resolving a conflict on comes back to review as usual."""
        self._factory()
        self._factory_project(project_id)
        stopped = 0
        for item in store.list_items(project_id):
            if item.get("automerge") and store.update_unlocked(project_id, item["item_id"], (item["status"],), removes=("automerge",)):
                store.add_event(project_id, item["item_id"], "automerge", "taken out of the merge queue (desktop app)")
                stopped += 1
        return stopped

    def _run_merge_queue(self, project: dict) -> dict:
        result = sync.merge_queue(project)
        if result["merged"]:
            self._backlog_changed(project["id"])
        return result

    @_locked
    def factory_tell_agent(self, project_id: str, item_id: str, text: str, remember: bool = False) -> dict:
        """Say something to whichever agent has, or will have, an item. While one is
        working (or the item is queued) it is a note the agent picks up mid-run; once
        the work is in review or failed, it sends the item back for changes."""
        self._factory()
        project = self._factory_project(project_id)
        text = (text or "").strip()
        if not text:
            raise ValueError("Say what the agent should do.")
        item = store.get_item(project_id, item_id)
        if not item:
            raise KeyError(f"There's no item '{item_id}' in '{project_id}'.")
        if item["status"] in (*store.ACTIVE, store.READY):
            store.add_event(project_id, item_id, "steer", f"note for the agent: {text[:300]}", text=text[:4000])
            how = "note"
        elif item["status"] in (store.IN_REVIEW, store.FAILED):
            self.factory_fix(project_id, item_id, text)
            how = "rework"
        else:
            raise RuntimeError("That item is finished. File a new issue for more work on it.")
        if remember:
            rules = (project.get("instructions") or "").rstrip()
            store.update_project(project_id, instructions=(f"{rules}\n- " if rules else "- ") + " ".join(text.split())[:600])
        return {"how": how, "remembered": bool(remember)}

    def factory_activity(self, project_id: str) -> list[dict]:
        """The latest history across a project's most recently touched items."""
        self._factory()
        items = sorted(store.list_items(project_id), key=lambda i: i.get("updated_at", ""), reverse=True)[:ACTIVITY_ITEMS]
        feed = []
        for item in items:
            for event in store.list_events(project_id, item["item_id"])[-25:]:
                feed.append({**self._event_view(event), "item_id": item["item_id"], "title": item.get("title") or ""})
        return sorted(feed, key=lambda e: (e["at"] or 0, e["key"]), reverse=True)[:120]

    # ---- projects ----------------------------------------------------------

    @_locked
    def factory_save_project(self, form: dict) -> dict:
        """Add a project, or update one (same id). Returns what happened so the
        UI can say whether the tracker answered and the webhook exists."""
        outputs = self._factory()
        text = lambda key: str(form.get(key) or "").strip()  # noqa: E731
        project_id, repo = text("id").lower(), text("repo_url").rstrip("/")
        if not _PROJECT_ID.match(project_id):
            raise ValueError("Give the project a short name: lowercase letters, digits and dashes (e.g. web).")
        new_repo = bool(form.get("new")) and form.get("repo_mode") == "new"
        if new_repo:
            if not text("repo_owner") or not _REPO_NAME.match(text("repo_name")):
                raise ValueError("Give the new repository an owner and a name (letters, digits, dots, dashes).")
        elif not _REPO_URL.match(repo):
            raise ValueError("The repository must be a GitHub URL like https://github.com/owner/repo")
        kind = text("tracker_type") or "github"
        if kind not in trackers.TRACKERS:
            raise ValueError(f"Unknown tracker '{kind}'.")
        tracker = {"type": kind}
        if kind == "github" and text("tracker_repo"):
            tracker["repo"] = text("tracker_repo")
        if kind == "jira":
            if not (text("jira_url") and text("jira_project") and text("tracker_secret")):
                raise ValueError("A Jira tracker needs the site URL, the project key and a credentials secret.")
            tracker.update(base_url=text("jira_url").rstrip("/"), project_key=text("jira_project"))
        if kind == "linear":
            if not (text("linear_team") and text("tracker_secret")):
                raise ValueError("A Linear tracker needs the team key and a credentials secret.")
            tracker["team_key"] = text("linear_team")
        if text("tracker_secret"):
            tracker["secret_id"] = text("tracker_secret")

        existing = store.get_project(project_id) or {}
        if existing and form.get("new"):
            raise ValueError(f"A project named '{project_id}' already exists. Pick another name, or edit it in the project's Configuration tab.")
        project = {**existing, "id": project_id, "repo_url": repo, "tracker": tracker,
                   "base_branch": text("base_branch") or DEFAULTS["base_branch"],
                   "trigger_label": text("trigger_label") or DEFAULTS["trigger_label"],
                   "auto_approve_plans": bool(form.get("auto_approve_plans")),
                   "review": form.get("review") is not False,
                   "approve_before_pr": bool(form.get("approve_before_pr")),
                   "resolve_conflicts": form.get("resolve_conflicts") is not False,
                   "auto_merge": bool(form.get("auto_merge")),
                   "cache_dependencies": form.get("cache_dependencies") is not False}
        if "github_account" in form:      # absent: keep whatever the project already uses
            account = text("github_account")
            chosen = None
            if account:
                from desktop.setup_api import SetupApi

                chosen = next((a for a in self.factory_github_accounts()["accounts"] if a["login"].lower() == account.lower()), None)
                if not chosen:
                    raise ValueError(f"The GitHub account '{account}' isn't connected. Add it first, then choose it.")
            # The default account is "no choice": the project uses whatever token is the default one.
            project["github_secret_id"] = SetupApi._account_secret_id(chosen["login"]) if chosen and not chosen["default"] else None
        if "related_repos" in form:
            project["related_repos"] = self._related_repos(form.get("related_repos"), repo, existing.get("related_repos") or [], project)
        for key, (low, high) in _LIMITS.items():
            raw = form.get(key)
            optional = key in _OPTIONAL_LIMITS
            if raw in (None, ""):
                if optional and key in form:      # asked for by name: no limit. Absent: keep what the project has
                    project[key] = None
                continue
            or_none = ", or left empty for no limit" if optional else ""
            try:
                value = int(raw)
            except (TypeError, ValueError):
                raise ValueError(f"{key.replace('_', ' ')} must be a number{or_none}.") from None
            if not low <= value <= high:
                raise ValueError(f"{key.replace('_', ' ')} must be between {low:,} and {high:,}{or_none}.")
            project[key] = value
        if "instructions" in form:
            project["instructions"] = text("instructions")[:MAX_INSTRUCTIONS] or None
        for key in ("price_in", "price_out"):       # dollars per million tokens, to show cost next to token counts
            if key in form:
                try:
                    project[key] = Decimal(str(form.get(key) or 0)) or None
                except ArithmeticError:
                    raise ValueError("Prices are dollars per million tokens, e.g. 3 or 0.25.") from None
                if project[key] is not None and not 0 < project[key] < 10000:
                    raise ValueError("Prices are dollars per million tokens, e.g. 3 or 0.25.")
        project["model_id"] = text("model_id") or None
        checks = []
        for line in text("checks").splitlines():
            name, sep, command = line.partition("=")
            if line.strip() and not (sep and name.strip() and command.strip()):
                raise ValueError(f"Write each check as name=command (got '{line.strip()}').")
            if line.strip():
                checks.append({"name": name.strip(), "command": command.strip()})
        project["checks"] = checks or None
        project["setup"] = [line.strip() for line in text("setup").splitlines() if line.strip()] or None
        created_repo = None
        if new_repo:   # last, so a form that doesn't validate never leaves a repo behind
            created_repo = self._create_repo(text("repo_owner"), text("repo_name"), text("repo_description"),
                                             form.get("repo_private") is not False,
                                             **({"project": project} if project.get("github_secret_id") else {}))
            project.update(repo_url=created_repo["url"], base_branch=created_repo["default_branch"])
        store.put_project({k: v for k, v in project.items() if k not in ("pk", "sk") and v is not None}, new=not existing)
        project = store.get_project(project_id)

        result = {"project": self._project_view(project), "created": not existing, "waiting": None, "tracker_error": None,
                  "repo_created": created_repo}
        try:
            result["waiting"] = len(trackers.for_project(project).list_issues(project_setting(project, "trigger_label")))
        except Exception as exc:  # noqa: BLE001 - saved anyway; the factory keeps trying
            result["tracker_error"] = str(exc)[:300]
        result["webhook"] = self._create_webhook(project, outputs) if form.get("webhook") else None
        return result

    # ---- GitHub repositories -----------------------------------------------

    @staticmethod
    def _related_repos(raw, main_repo: str, before: list, project: dict | None = None) -> list[dict]:
        """Validate the related-repositories list from the form. Each newly added repo is
        checked with the factory's token, since agents can only read what the token can."""
        if isinstance(raw, str):
            raw = json.loads(raw or "[]")
        known, out = {r.get("url") for r in before}, []
        main = main_repo.lower().removesuffix(".git")
        for entry in raw or []:
            text = str((entry or {}).get("url") or "").strip().rstrip("/").removesuffix(".git")
            if not text:
                continue
            url = text if text.startswith("https://") else f"https://github.com/{text}"
            if not _REPO_URL.match(url):
                raise ValueError(f"'{text}' isn't a GitHub repository. Use owner/name or https://github.com/owner/name.")
            if url.lower() == main or any(r["url"].lower() == url.lower() for r in out):
                continue
            writable = bool(entry.get("writable"))
            was = next((r for r in before if r.get("url") == url), None)
            if was is None or (writable and not was.get("writable")):
                try:
                    found, _ = GitHub(repo_from_url(url), secrets.github_token(project)).call("GET", "")
                except http.HttpError as exc:
                    raise ValueError(f"The factory's GitHub token can't read {repo_from_url(url)} (HTTP {exc.status}). "
                                     "Give the token access to it, or leave it out.") from None
                if writable and not ((found or {}).get("permissions") or {}).get("push"):
                    raise ValueError(f"The factory's GitHub token can read {repo_from_url(url)} but can't push to it, so agents "
                                     "can't change it. Give the token write access, or leave it read-only.")
            out.append({"url": url, "note": " ".join(str(entry.get("note") or "").split())[:300],
                        **({"writable": True} if writable else {})})
        if len(out) > MAX_RELATED_REPOS:
            raise ValueError(f"A project can have at most {MAX_RELATED_REPOS} related repositories.")
        return out

    def factory_related_repos(self, project_id: str) -> dict:
        """For the Related repositories picker: the repos the factory's token can read
        (`candidates`), and the ones this project's code refers to (`suggested`)."""
        self._factory()
        project = self._factory_project(project_id)
        token = secrets.github_token(project)
        main = repo_from_url(project["repo_url"])
        raw = GitHub("", token).pages(f"{GITHUB_API}/user/repos?per_page=100&sort=pushed", limit=400, absolute=True)
        owner = main.split("/")[0].lower()
        candidates = [{"url": r["html_url"], "name": r["full_name"], "description": (r.get("description") or "")[:200],
                       "private": bool(r.get("private"))}
                      for r in raw if r["full_name"].lower() != main.lower() and not r.get("archived")]
        candidates.sort(key=lambda c: (c["name"].split("/")[0].lower() != owner, c["name"].lower()))   # same owner first
        by_name = {c["name"].lower(): c for c in candidates}

        host, found = GitHub(main, token), {}
        for path in _REFERENCE_FILES:
            try:
                blob, _ = host.call("GET", f"/contents/{path}")
                text = base64.b64decode(blob.get("content") or "").decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 - most of these files won't exist in a given repo
                continue
            for match in _GITHUB_REF.finditer(text):
                name = f"{match.group(1)}/{match.group(2).removesuffix('.git')}".lower()
                if name in by_name:
                    found.setdefault(name, path)
        suggested = [{**by_name[name], "reason": f"referenced in {path}"} for name, path in found.items()]
        return {"candidates": candidates, "suggested": suggested}

    def factory_github_owners(self, account: str = "") -> dict:
        """Where a GitHub account's token can create a repository: the account
        itself and its organizations. `account` is a connected account's login;
        empty means the deployment's default one."""
        self._factory()
        client = GitHub("", self._account_token(account))
        user, _ = client.call("GET", f"{GITHUB_API}/user", absolute=True)
        try:
            orgs = client.pages(f"{GITHUB_API}/user/orgs?per_page=100", limit=100, absolute=True)
        except http.HttpError:
            orgs = []
        return {"user": user["login"], "orgs": sorted(o["login"] for o in orgs)}

    def _create_repo(self, owner: str, name: str, description: str, private: bool, project: dict | None = None) -> dict:
        client = GitHub("", secrets.github_token(project))
        user, _ = client.call("GET", f"{GITHUB_API}/user", absolute=True)
        path = "/user/repos" if owner.lower() == user["login"].lower() else f"/orgs/{owner}/repos"
        try:
            # auto_init gives the repo a first commit, so agents have a branch to start from.
            repo, _ = client.call("POST", GITHUB_API + path, {
                "name": name, "description": description, "private": bool(private), "auto_init": True,
                "has_issues": True}, absolute=True)
        except http.HttpError as exc:
            if exc.status == 422 and "already exists" in exc.body:
                raise ValueError(f"{owner}/{name} already exists on GitHub. Pick another name, or connect it as an "
                                 "existing repo.") from None
            if exc.status in (401, 403, 404):
                raise RuntimeError(f"The factory's GitHub token isn't allowed to create repositories under {owner}. "
                                   "A classic token needs the 'repo' scope; a fine-grained one needs Administration "
                                   "write access.") from None
            raise
        return {"url": repo["html_url"], "full_name": repo["full_name"], "default_branch": repo.get("default_branch") or "main",
                "private": repo.get("private", private)}

    # ---- GitHub accounts ---------------------------------------------------
    #
    # A deployment can hold tokens for several GitHub accounts; one is the default, and a
    # project chooses any of them (its github_secret_id). desktop/setup_api.py owns how they
    # are stored; these are the same operations for the app once the factory is deployed.

    def _account_token(self, login: str = "") -> str:
        from desktop.setup_api import SetupApi

        token = SetupApi._read_token(SetupApi._secrets_client(self._factory_config()[0]), SetupApi._account_secret_id(login)) if login else None
        return token or secrets.github_token()      # the default account may have no secret of its own

    def factory_github_accounts(self) -> dict:
        """The GitHub accounts projects can be connected through, the default first."""
        from desktop.setup_api import SetupApi

        self._factory()
        return SetupApi._list_accounts(self._factory_config()[0], store.list_projects())

    @_locked
    def factory_add_github_account(self, token: str) -> dict:
        """Check a token with GitHub and store it as an account projects can be
        connected through. Adding an account again replaces its token."""
        from desktop.setup_api import SetupApi

        self._factory()
        return SetupApi._add_account(self._factory_config()[0], token)

    @_locked
    def factory_default_github_account(self, login: str) -> None:
        """Make an account the default for new projects. Projects on the previous default keep it."""
        from desktop.setup_api import SetupApi

        self._factory()
        SetupApi._set_default_account(self._factory_config()[0], login, store.list_projects(),
                                      lambda project_id, secret_id: store.update_project(project_id, github_secret_id=secret_id))

    @_locked
    def factory_remove_github_account(self, login: str) -> None:
        """Forget a GitHub account and delete its token from AWS."""
        from desktop.setup_api import SetupApi

        self._factory()
        SetupApi._remove_account(self._factory_config()[0], login, store.list_projects())

    # ---- backlog -----------------------------------------------------------

    def factory_backlog(self, project_id: str, refresh: bool = False, full: bool = False) -> dict:
        """Open issues in the project's tracker that haven't been handed to
        the agents: no trigger label, and not already an item in play. The
        board's Backlog column gets the newest ones the tracker lists by
        default; `full` is every one of them, for the "See all" view."""
        self._factory()
        full = bool(full)
        with self._factory_state_lock:
            # This project's cached backlogs. An action that changes the backlog drops the whole entry (_backlog_changed),
            # and so does an account switch: after either, `mine` is no longer what the cache holds.
            mine = FactoryApi._factory_backlogs.setdefault(project_id, {})
            cached = mine.get(full)
        if cached and cached[0] > time.time() and not refresh:
            return cached[1]
        project = self._factory_project(project_id)
        try:
            tracker, trigger = trackers.for_project(project), project_setting(project, "trigger_label")
            issues = tracker.list_backlog(trigger, limit=None) if full else tracker.list_backlog(trigger)
        except Exception as exc:  # noqa: BLE001 - the tab says why instead of the app erroring
            return {"supported": True, "error": str(exc)[:300], "issues": []}
        if issues is None:
            return {"supported": False, "issues": []}
        # In play, or merged while the tracker still shows the issue open (the factory's own
        # close didn't go through). A merged issue someone reopened later is backlog again.
        items = store.list_items(project_id)
        in_play = {i["item_id"] for i in items
                   if i["status"] not in (store.CANCELLED, store.DONE)
                   or (i["status"] == store.DONE and i.get("merged") and not i.get("issue_closed"))}
        now = time.time()
        with self._factory_state_lock:
            FactoryApi._factory_closed = {key: until for key, until in FactoryApi._factory_closed.items() if until > now}
            in_play |= {issue for pid, issue in FactoryApi._factory_closed if pid == project_id}
        prd_label = project_setting(project, "prd_label")
        def entry(i, **more):
            return {"id": i.id, "title": i.title, "url": i.url, "labels": i.labels, "prd": prd_label in i.labels, "body": i.body or "", **more}

        listed = [entry(i) for i in issues if i.id not in in_play and not any(label.startswith("factory:") for label in i.labels)]
        # Taken back from the agents, but the tracker hasn't let go of the trigger label yet (see
        # sync.unlabel), so the listing above leaves it out. It is backlog all the same: without
        # this it would be on neither the board nor the backlog until the removal goes through.
        held = []
        for item in items:
            if item["status"] != store.CANCELLED or item.get("unlabelling") != sync.UNLABEL_PENDING \
                    or any(e["id"] == item["item_id"] for e in listed):
                continue
            try:
                issue = tracker.get_issue(item["item_id"])
            except Exception:  # noqa: BLE001 - it shows up once the tracker answers
                continue
            if issue is not None and issue.open:
                held.append(entry(issue, unlabelling=True, unlabel_error=item.get("unlabel_error") or ""))
        backlog = {"supported": True, "issues": held + listed}
        expires = time.time() + (BACKLOG_ALL_CACHE_SECONDS if full else BACKLOG_CACHE_SECONDS)
        with self._factory_state_lock:
            # Not kept when the entry was dropped while the tracker answered: this is the backlog from before that.
            if FactoryApi._factory_backlogs.get(project_id) is mine:
                mine[full] = (expires, backlog)
        return backlog

    @staticmethod
    def _queue_now(project: dict, issue, tracker) -> None:
        """Put an issue we just labelled straight on the board. Asking the tracker to
        list labelled issues right away often misses it (GitHub's lists lag behind
        writes), which left new issues invisible until a later sync.

        One whose dependency links can't be read just now is not put there: it has its
        label, and the next sync queues it once it knows what the issue waits for."""
        if issue is None:
            return
        try:
            sync.queue_issue(project, issue, tracker)
        except sync.LinksUnread as exc:
            print(f"issue {project['id']}/{issue.id} not queued yet: {exc}")
            return
        store.update_project(project["id"], last_synced=int(time.time()))

    @_locked
    def factory_hand_off(self, project_id: str, issue_id: str, prd: bool = False) -> None:
        """Give a backlog issue to the agents: label it and queue it now."""
        self._factory()
        project = self._factory_project(project_id)
        tracker = trackers.for_project(project)
        if not tracker.get_issue(issue_id):
            raise KeyError(f"The tracker has no issue '{issue_id}'.")
        if prd:
            tracker.add_label(issue_id, project_setting(project, "prd_label"))
        tracker.add_label(issue_id, project_setting(project, "trigger_label"))
        self._queue_now(project, tracker.get_issue(issue_id), tracker)
        self._backlog_changed(project_id)

    def _create_webhook(self, project: dict, outputs: dict) -> dict:
        url = outputs.get("WebhookUrl", "") + project["id"]
        try:
            GitHub(repo_from_url(project["repo_url"]), secrets.github_token(project)).call("POST", "/hooks", {
                "name": "web", "active": True, "events": WEBHOOK_EVENTS,
                "config": {"url": url, "content_type": "json", "secret": secrets.get(outputs["WebhookSecretId"])}})
            return {"ok": True, "url": url}
        except http.HttpError as exc:
            if exc.status == 422 and "already exists" in exc.body:
                return {"ok": True, "url": url, "existing": True}
            hint = "the GitHub token needs webhook admin rights on the repo" if exc.status in (403, 404) else str(exc)[:200]
            return {"ok": False, "url": url, "error": hint}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "url": url, "error": _aws_message(exc)[:200]}

    def factory_create_webhook(self, project_id: str) -> dict:
        outputs = self._factory()
        project = self._factory_project(project_id)
        return self._create_webhook(project, outputs)

    def factory_webhook_info(self, project_id: str) -> dict:
        outputs = self._factory()
        return {"url": outputs.get("WebhookUrl", "") + project_id, "events": WEBHOOK_EVENTS,
                "secret_id": outputs.get("WebhookSecretId", "")}

    def factory_copy_webhook_secret(self) -> str:
        """The shared webhook secret, for pasting into a tracker's webhook form."""
        return secrets.get(self._factory()["WebhookSecretId"])

    @_locked
    def factory_remove_project(self, project_id: str, force: bool = False) -> None:
        self._factory()
        self._factory_project(project_id)
        active = [i for i in store.list_items(project_id) if i["status"] in store.ACTIVE]
        if active and not force:
            raise RuntimeError(f"{len(active)} agent(s) are working on this project. Pause it and let them finish first.")
        store.delete_project(project_id)

    # ---- steering ----------------------------------------------------------

    @_locked
    def factory_create_issue(self, project_id: str, title: str, body: str = "", prd: bool = False,
                             queue: bool = True, depends_on: list | None = None, target_branch: str = "") -> dict:
        """File an issue in the project's tracker. With `queue` it is labelled
        for the factory and queued without waiting for the next poll;
        otherwise it only lands in the tracker's backlog.

        `depends_on` are the ids of the project's issues this one waits for. They
        are set as the tracker's dependency links and nothing about them goes into
        the body. The order is create, link, label (`filing.file_issue`), so no
        agent can pick the issue up before it is linked. If a link can't be set, the
        issue stays filed, but it is not handed to the agents and not queued.

        `target_branch` is the branch the issue should be worked against instead of
        the project's base branch. The issue is filed with the label `base:<branch>`
        (`factory/target.py`), an ordinary label it has from creation, so it is there
        before the trigger label. The label is added even when the branch is the
        project's base branch. Empty: no such label. A name that isn't a valid
        branch name raises ValueError, and nothing is filed.

        Returns `item_id` and `url`; `queued`: it was handed to the agents;
        `linked`: the ids it now waits for; `unlinked`: [{"id", "reason"}] for each
        link that couldn't be set; `refused`: why the tracker wouldn't take the
        trigger label once the links were set ("" when it did, or wasn't asked)."""
        self._factory()
        project = self._factory_project(project_id)
        title = (title or "").strip()
        if not title:
            raise ValueError("Give the issue a title.")
        if depends_on is not None and not isinstance(depends_on, (list, tuple)):
            raise ValueError("depends_on is a list of issue ids.")
        deps = [dep for dep in (str(d).strip() for d in depends_on or []) if dep]
        branch = target_branch.strip() if isinstance(target_branch, str) else target_branch
        if branch and not target.valid(branch):
            raise ValueError(f"'{branch}' is not a valid branch name.")
        labels = [project_setting(project, "prd_label")] if prd else []
        if branch:
            labels.append(target.label(branch))
        tracker = trackers.for_project(project)
        filed = filing.file_issue(
            tracker, title, (body or "").strip(), labels,
            hand_over=project_setting(project, "trigger_label") if queue else None, deps=deps)
        issue = filed.issue
        if filed.handed_over:
            if filed.linked:
                # The issue `create_issue` returned was read before its links were set: read it again,
                # so that it goes on the board with what it waits for.
                try:
                    issue = tracker.get_issue(issue.id)
                except Exception as exc:  # noqa: BLE001 - it is filed and labelled: the next sync queues it
                    print(f"issue {project_id}/{filed.issue.id} not queued yet: it couldn't be read again ({exc})")
                    issue = None
            self._queue_now(project, issue, tracker)
        self._backlog_changed(project_id)
        return {"item_id": filed.issue.id, "url": filed.issue.url, "queued": filed.handed_over, "linked": filed.linked,
                "unlinked": [{"id": dep, "reason": reason} for dep, reason in filed.failed.items()],
                "refused": filed.refused}

    @_locked
    def factory_retry(self, project_id: str, item_id: str) -> None:
        self._factory()
        if not sync.requeue(self._factory_project(project_id), item_id, "retry requested from the desktop app"):
            raise RuntimeError("Only failed or cancelled items can be retried.")

    @_locked
    def factory_cancel(self, project_id: str, item_id: str) -> dict:
        """Stop an item: take it out of the queue, or away from the agent working on it.
        The issue stays open and goes back to the backlog; nothing unpublished is pushed."""
        self._factory()
        project = self._factory_project(project_id)
        stopped = sync.stop(project, item_id, "stopped from the desktop app")
        if not stopped:
            raise RuntimeError("That item is already finished, so there is nothing to stop.")
        self._backlog_changed(project_id)    # it is a backlog issue again
        sandbox = False
        if stopped["session_id"]:
            # The agent would notice within a minute that the item is no longer its own; shutting
            # its sandbox down ends the model calls now. Not fatal if this can't be done.
            arn = (self._config().get("arn") if hasattr(self, "_config") else "") or os.environ.get("AGENT_RUNTIME_ARN", "")
            try:
                if arn:
                    boto3.client("bedrock-agentcore", region_name=self._factory_config()[0]).stop_runtime_session(
                        agentRuntimeArn=arn, runtimeSessionId=stopped["session_id"], qualifier="DEFAULT")
                    sandbox = True
            except (ClientError, BotoCoreError):
                pass
        return {"was": stopped["was"], "sandbox_stopped": sandbox}

    @_locked
    def factory_open_pr(self, project_id: str, item_id: str) -> dict:
        """Approve an item's changes: open the pull request the agent prepared."""
        self._factory()
        project = self._factory_project(project_id)
        item = store.get_item(project_id, item_id)
        if not item:
            raise KeyError(f"No item '{item_id}' in {project_id}.")
        pr = sync.open_pending_pr(project, item, "approved in the desktop app")
        return {"pr_number": pr["number"], "pr_url": pr["html_url"]}

    @_locked
    def factory_close_issue(self, project_id: str, issue_id: str, close_pr: bool = False) -> dict:
        """Drop an issue for good: take it back from the agents if they have it, close
        it in the tracker as not planned, and optionally close its pull request."""
        self._factory()
        project = self._factory_project(project_id)
        tracker = trackers.for_project(project)
        if not tracker.can_close:
            raise RuntimeError("This project's tracker can't close issues from here. Close this one in the tracker.")
        item = store.get_item(project_id, issue_id)
        if item and item["status"] in store.ACTIVE:
            raise RuntimeError("An agent is working on that item right now. Pause the project, then close it once it stops.")
        if item and item["status"] in (store.READY, store.FAILED, store.IN_REVIEW):
            if not sync.cancel(project, issue_id, "issue closed from the desktop app"):
                raise RuntimeError("An agent just picked that item up. Pause the project, then close it once it stops.")
        elif item and item["status"] == store.CANCELLED:
            store.add_event(project_id, issue_id, "cancelled", "issue closed from the desktop app")
        tracker.close_issue(issue_id)
        with self._factory_state_lock:
            FactoryApi._factory_closed[(project_id, str(issue_id))] = time.time() + CLOSED_LAG_SECONDS
        self._backlog_changed(project_id)
        result = {"closed": True, "pr_closed": False, "pr_error": ""}
        if close_pr and item and item.get("pr_number"):
            try:   # the issue is already closed; a pull request that won't close is reported, not fatal
                GitHub(repo_from_url(project["repo_url"]), secrets.github_token(project)).call(
                    "PATCH", f"/pulls/{int(item['pr_number'])}", {"state": "closed"})
                result["pr_closed"] = True
            except Exception as exc:  # noqa: BLE001
                result["pr_error"] = str(exc)[:200]
        return result

    @_locked
    def factory_fix(self, project_id: str, item_id: str, feedback: str) -> None:
        """Send an item with an open pull request back to an agent with instructions."""
        self._factory()
        project = self._factory_project(project_id)
        feedback = (feedback or "").strip()
        if not feedback:
            raise ValueError("Say what the agent should change.")
        item = store.get_item(project_id, item_id)
        if not item or item.get("status") not in (store.IN_REVIEW, store.FAILED):
            raise RuntimeError("Only items in review (or failed) can be sent back for changes.")
        if not sync.rework(project, item, "desktop app", feedback):
            raise RuntimeError(f"This pull request has already been reworked {item.get('rework_count', 0)} times, "
                               "the project's limit. Raise 'rework rounds' in the project's Configuration tab to allow more.")

    @_locked
    def factory_approve(self, project_id: str, item_id: str, only: list | None = None) -> dict:
        """Release a planned PRD's sub-tasks to the agents: all of them, or `only` these issue ids.
        Returns {"released": how many are now queued, "failed": [{"id", "reason"}]}; raises when
        none could be released."""
        self._factory()
        project = self._factory_project(project_id)
        item = store.get_item(project_id, item_id)
        if not item or item.get("status") != store.PLANNED:
            raise RuntimeError("That isn't a planned PRD waiting for approval.")
        if only is not None and not only:
            raise ValueError("Choose at least one sub-task to release.")
        result = sync.release_plan(project, item, only)
        failed = [{"id": issue_id, "reason": why} for issue_id, why in result["failed"].items()]
        if failed and not result["released"]:
            raise RuntimeError("Nothing was released: " + "; ".join(f"#{f['id']}: {f['reason']}" for f in failed) + ". Try again in a moment.")
        return {"released": len(result["released"]), "failed": failed}

    def factory_mcp_command(self) -> dict:
        """The commands that connect Claude Code (`command`) and Codex (`codex`) to this factory
        (desktop/mcp_server.py), built from the Python this app runs on. Codex's also names this
        checkout as PYTHONPATH, so the server is found whichever folder Codex starts it in."""
        from desktop.setup_api import PROJECT_ROOT
        server = f"{shlex.quote(sys.executable)} -m desktop.mcp_server"
        return {"command": f"claude mcp add --scope user software-factory -- {server}",
                "codex": f"codex mcp add software-factory --env {shlex.quote(f'PYTHONPATH={PROJECT_ROOT}')} -- {server}"}

    def factory_default_model(self) -> dict:
        """The model agents use unless their project names one. `live` says whether this
        deployment reads it at the start of each run, so it can be changed without a redeploy."""
        self._factory()
        saved = store.get_settings().get("model_id") or ""
        deployed = (self._config().get("model_id") if hasattr(self, "_config") else "") or ""
        return {"model_id": saved or deployed, "live": bool(saved)}

    @_locked
    def factory_set_default_model(self, model_id: str) -> dict:
        """Change the model agents use by default. Takes effect on the next run."""
        from desktop.setup_api import SetupApi

        self._factory()
        model_id = str(model_id or "").strip()
        if not store.get_settings().get("model_id"):
            # Set by the deploy that also ships the agents which read it.
            raise RuntimeError("This deployment was made before the model could be changed here. "
                               "Run setup and choose Update the deployment once; after that it can.")
        SetupApi._require_model(self._factory_config()[0], model_id)
        store.set_default_model(model_id)
        if hasattr(self, "_save_config"):
            self._save_config(model_id=model_id)
        return self.factory_default_model()

    @_locked
    def factory_pause(self, project_id: str | None, paused: bool) -> None:
        """Pause or resume one project, or (project_id None) the whole factory.
        Agents already working finish; no new ones start."""
        self._factory()
        if project_id:
            self._factory_project(project_id)
            store.update_project(project_id, paused=bool(paused))
        else:
            store.set_paused(bool(paused))

    def factory_sync(self) -> dict:
        """Run a scheduler tick now instead of waiting for the next minute."""
        outputs = self._factory()
        region, _ = self._factory_config()
        response = boto3.client("lambda", region_name=region).invoke(FunctionName=outputs["TickFunctionName"])
        result = json.loads(response["Payload"].read() or "{}")
        if response.get("FunctionError"):
            raise RuntimeError(f"The scheduler tick failed: {result.get('errorMessage', result)}")
        return result
