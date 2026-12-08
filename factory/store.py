"""Factory state in one DynamoDB table: projects, work items, locks, events.

The important part is the lock. An agent may only work an item it has
claimed, and claiming is a single conditional write, so DynamoDB itself
decides which of two racing agents wins:

    claim_item      READY and unlocked (or lock expired) -> CLAIMED, owned by us
    renew_lock      extend the lease, only while we still own it
    update_locked   any write by a worker, only while it still owns the lock
    expire_lock     take an item away from a worker whose lease ran out

Every claim also bumps `fence`, a counter that only goes up. A worker that
stalls, loses its lease, and wakes up later still carries the old fence, so
all of its writes fail from then on - it can't overwrite the agent that
replaced it.

Table layout (pk / sk):
    PROJECT            / <project id>          project config
    ITEMS#<project>    / <item id>             one work item per tracker issue
    SLOTS#<project>    / <nnn>                 concurrency slots (leases too)
    PRS#<project>      / <pr number>           pull request -> item id
    EVENTS#<p>#<item>  / <time>#<random>       audit trail, expires by TTL
    BASELINE#<project> / <cache key>           what the checks do on one state of the code, expires by TTL
    SESSIONS           / <session id>          sandboxes that finished, to shut down
    FACTORY            / SETTINGS              global pause switch
Index `status-index` (gsi1pk = STATUS#<status>, gsi1sk = priority#created#id)
lists items by status in the order they should be worked.
"""

import datetime
import os
import threading
import time
import uuid
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from . import config

READY = "READY"            # waiting for an agent
CLAIMED = "CLAIMED"        # locked by the dispatcher, sandbox starting
RUNNING = "RUNNING"        # an agent is working on it
IN_REVIEW = "IN_REVIEW"    # pull request open, waiting for humans / CI
PLANNED = "PLANNED"        # a PRD whose sub-tasks have been created
DONE = "DONE"              # merged / closed
FAILED = "FAILED"          # gave up; needs a human
CANCELLED = "CANCELLED"    # trigger label removed or PR closed unmerged

ACTIVE = (CLAIMED, RUNNING)
ALL_STATUSES = (READY, CLAIMED, RUNNING, IN_REVIEW, PLANNED, DONE, FAILED, CANCELLED)


def item_state(item: dict) -> str:
    """An item's state in a few words, for everything that prints it as text (the chat's tools
    and item facts, the MCP server, the CLI). `phase` is the sandbox's own progress marker: only
    the agent holding the item writes it, so it is read here for a working item and nowhere else.
    Takes a stored item or the desktop's view of one (`awaiting_approval` instead of `pending_pr`).

        RUNNING/coding        IN_REVIEW/pull request open        DONE/merged        READY
    """
    status = item.get("status") or ""
    if status in ACTIVE:
        detail = item.get("phase")
    elif status == IN_REVIEW:
        # A pull request number wins: `pending_pr` is removed when the pull request is opened.
        detail = ("pull request open" if item.get("pr_number")
                  else "waiting for a person to open the pull request"
                  if item.get("pending_pr") or item.get("awaiting_approval") else "")
    elif status == DONE:
        detail = ("merged" if item.get("merged") else "sub-tasks finished" if item.get("kind") == "prd"
                  else "issue closed")
    else:
        detail = ""
    return f"{status}/{detail}" if detail else status


def merged_elsewhere(blocker: dict, branch: str, base_branch: str = "") -> str | None:
    """The branch a finished item's work is on while that keeps an item targeting `branch`
    waiting for it, None when it does not. `blocker` is a DONE item. Its work is where the
    dependent needs it when it was not merged at all (its issue was closed by hand, or it is a
    finished PRD), when it targets `branch` itself (an item's target is fixed once work on it
    starts, so that is the branch its pull request was merged into), or when `branch` is in its
    `landed_on`: what the dispatcher noted when it found the work had reached that branch too.
    A target is the item's `target_branch`, or `base_branch` for an item without one."""
    if not blocker.get("merged"):
        return None
    landed = blocker.get("target_branch") or base_branch
    if landed == branch or branch in (blocker.get("landed_on") or []):
        return None
    return landed


def unfinished_deps(item: dict, by_id: dict, base_branch: str = "") -> list[str]:
    """The ids of the issues `item` still waits for, in the order of its `deps`. `by_id` is the
    project's items by id, `base_branch` the project's base branch: the target of an item
    without a `target_branch`. A dependency the factory has an item for is finished when that
    item is DONE and its work is on the branch `item` targets (`merged_elsewhere`). One it has
    no item for (an issue nobody handed over, or one in another repository) is finished once
    its issue is closed, which is read from the item's `deps_info`: what the tracker said when
    the item was last synced. Nothing known about it counts as unfinished."""
    info = item.get("deps_info") or {}
    held = landed_elsewhere(item, by_id, base_branch)
    waiting = []
    for dep in item.get("deps") or []:
        other = by_id.get(dep)
        if (other.get("status") != DONE or dep in held) if other else ((info.get(dep) or {}).get("open") is not False):
            waiting.append(dep)
    return waiting


def landed_elsewhere(item: dict, by_id: dict, base_branch: str = "") -> dict[str, str]:
    """The dependencies of `item` that are finished and merged, and that it still waits for
    only because they were merged into another branch than the one it targets and are not
    known to have reached it since: each one's id -> the branch it was merged into."""
    branch = item.get("target_branch") or base_branch
    held = {}
    for dep in item.get("deps") or []:
        other = by_id.get(dep)
        landed = merged_elsewhere(other, branch, base_branch) if other and other.get("status") == DONE else None
        if landed is not None:
            held[dep] = landed
    return held


_handles = threading.local()     # each thread's own table handle: a boto3 resource is not safe to share between threads
_current = object()              # replaced by reset(): a handle made before that is not used again, on any thread
# A botocore Config for every table handle this process makes from now on (timeouts, attempts), or None for boto's own.
# The Lambdas, the sandbox and the CLI leave it None. The desktop app sets it (desktop/factory_api.py), because a person
# is waiting for its answer. Like the config: set it first, then call reset().
CLIENT_CONFIG = None


def table():
    """This thread's handle on the factory's table. A thread makes its own the first time it asks,
    and again after `reset()`, whichever thread called that."""
    current = _current      # read before the config: a handle built while the config is being changed is from before the reset that follows
    if getattr(_handles, "made_for", None) is not current:
        limits = {"config": CLIENT_CONFIG} if CLIENT_CONFIG is not None else {}     # nothing set: the call is the one it always was
        _handles.table = boto3.resource("dynamodb", region_name=config.REGION, **limits).Table(config.TABLE_NAME)
        _handles.made_for = current
    return _handles.table


def reset() -> None:
    """Forget every thread's table handle (tests, or after changing config). Change the config
    first and call this after, so that no handle made from the old values outlives the call."""
    global _current
    _current = object()


def _plain(value):
    """DynamoDB hands numbers back as Decimal; turn them into int/float."""
    if isinstance(value, Decimal):
        return int(value) if value % 1 == 0 else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(v) for v in value]
    return value


def _stored(value):
    """The reverse: DynamoDB rejects floats and empty sets."""
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _stored(v) for k, v in value.items() if v is not None}
    if isinstance(value, (list, tuple, set)):
        return [_stored(v) for v in value]
    return value


def _iso(ts: float | None = None) -> str:
    return datetime.datetime.fromtimestamp(ts or time.time(), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _lost(exc: ClientError) -> bool:
    return exc.response["Error"]["Code"] == "ConditionalCheckFailedException"


def _query_all(**kwargs) -> list[dict]:
    items, start = [], None
    while True:
        if start:
            kwargs["ExclusiveStartKey"] = start
        page = table().query(**kwargs)
        items.extend(page.get("Items", []))
        start = page.get("LastEvaluatedKey")
        if not start or ("Limit" in kwargs and len(items) >= kwargs["Limit"]):
            return _plain(items)


def _update(key: dict, sets: dict, removes: tuple = (), adds: dict | None = None,
            condition: str | None = None, names: dict | None = None, values: dict | None = None) -> dict | None:
    """One conditional UpdateItem. Returns the new item, or None when the
    condition didn't hold (someone else owns the item, or it moved on)."""
    names, values, parts = dict(names or {}), dict(values or {}), []
    if sets:
        clauses = []
        for i, (attr, value) in enumerate(sets.items()):
            names[f"#s{i}"], values[f":s{i}"] = attr, _stored(value)
            clauses.append(f"#s{i} = :s{i}")
        parts.append("SET " + ", ".join(clauses))
    if adds:
        clauses = []
        for i, (attr, value) in enumerate(adds.items()):
            names[f"#a{i}"], values[f":a{i}"] = attr, value
            clauses.append(f"#a{i} :a{i}")
        parts.append("ADD " + ", ".join(clauses))
    if removes:
        for i, attr in enumerate(removes):
            names[f"#r{i}"] = attr
        parts.append("REMOVE " + ", ".join(f"#r{i}" for i in range(len(removes))))
    kwargs = {"Key": key, "UpdateExpression": " ".join(parts), "ReturnValues": "ALL_NEW"}
    if names:
        kwargs["ExpressionAttributeNames"] = names
    if values:
        kwargs["ExpressionAttributeValues"] = values
    if condition:
        kwargs["ConditionExpression"] = condition
    try:
        return _plain(table().update_item(**kwargs)["Attributes"])
    except ClientError as exc:
        if _lost(exc):
            return None
        raise


# ---- settings and projects -------------------------------------------------

def get_settings() -> dict:
    return _plain(table().get_item(Key={"pk": "FACTORY", "sk": "SETTINGS"}).get("Item") or {})


def set_paused(paused: bool) -> None:
    _update({"pk": "FACTORY", "sk": "SETTINGS"}, {"paused": paused, "updated_at": _iso()})


def set_default_model(model_id: str) -> None:
    _update({"pk": "FACTORY", "sk": "SETTINGS"}, {"model_id": model_id, "updated_at": _iso()})


def default_model() -> str:
    """The model agents use unless their project names one: the one saved in the factory's
    settings, which can change at any time, else the one the runtime was deployed with."""
    try:
        saved = get_settings().get("model_id")
    except Exception:  # noqa: BLE001 - no table (a runtime deployed without the factory), or it can't be read
        saved = None
    return saved or os.environ.get("BEDROCK_MODEL_ID") or "us.anthropic.claude-sonnet-5"


def put_project(project: dict, new: bool = False) -> None:
    """Save a whole project. `new` says it is being connected now, which stamps created_at."""
    item = _stored({**({"created_at": _iso()} if new else {}), **project, "pk": "PROJECT", "sk": project["id"], "updated_at": _iso()})
    table().put_item(Item=item)


def update_project(project_id: str, **attrs) -> None:
    _update({"pk": "PROJECT", "sk": project_id}, attrs, condition="attribute_exists(pk)")


def get_project(project_id: str) -> dict | None:
    return _plain(table().get_item(Key={"pk": "PROJECT", "sk": project_id}).get("Item"))


def list_projects() -> list[dict]:
    return _query_all(KeyConditionExpression=Key("pk").eq("PROJECT"))


def delete_project(project_id: str) -> None:
    table().delete_item(Key={"pk": "PROJECT", "sk": project_id})


# ---- usage -----------------------------------------------------------------

def _month(ts: float | None = None) -> str:
    return time.strftime("%Y-%m", time.gmtime(ts))


def add_usage(project_id: str, input_tokens: int, output_tokens: int, month: str | None = None, *,
              cache_read_tokens: int = 0, cache_write_tokens: int = 0) -> None:
    """Add one run's tokens to the project's total for the month. `input_tokens` is all input, cached
    or not; the cache counts say how much of it was read from the prompt cache and written to it."""
    if input_tokens or output_tokens:
        _update({"pk": f"USAGE#{project_id}", "sk": month or _month()}, {"updated_at": _iso()},
                adds={"input_tokens": int(input_tokens), "output_tokens": int(output_tokens), "runs": 1,
                      "cache_read_tokens": int(cache_read_tokens), "cache_write_tokens": int(cache_write_tokens)})


def get_usage(project_id: str, month: str | None = None) -> dict:
    month = month or _month()
    found = _plain(table().get_item(Key={"pk": f"USAGE#{project_id}", "sk": month}).get("Item") or {})
    return {"month": month, "input_tokens": int(found.get("input_tokens") or 0),
            "output_tokens": int(found.get("output_tokens") or 0), "runs": int(found.get("runs") or 0),
            "cache_read_tokens": int(found.get("cache_read_tokens") or 0),      # absent from records made before caching
            "cache_write_tokens": int(found.get("cache_write_tokens") or 0)}


# ---- work items ------------------------------------------------------------

def _item_key(project_id: str, item_id: str) -> dict:
    return {"pk": f"ITEMS#{project_id}", "sk": str(item_id)}


def _sort_key(priority: int, created_at: str, item_id: str) -> str:
    return f"{max(0, min(9, int(priority)))}#{created_at}#{item_id}"


def get_item(project_id: str, item_id: str) -> dict | None:
    return _plain(table().get_item(Key=_item_key(project_id, item_id), ConsistentRead=True).get("Item"))


def list_items(project_id: str) -> list[dict]:
    return _query_all(KeyConditionExpression=Key("pk").eq(f"ITEMS#{project_id}"))


def query_status(status: str, limit: int | None = None) -> list[dict]:
    """Items in `status`, highest priority first, oldest first within one."""
    kwargs = {"IndexName": "status-index", "KeyConditionExpression": Key("gsi1pk").eq(f"STATUS#{status}")}
    if limit:
        kwargs["Limit"] = limit
    return _query_all(**kwargs)


def upsert_item(project_id: str, item_id: str, fields: dict, new: dict | None = None) -> dict | None:
    """Record a tracker issue. A new issue becomes a READY item; an existing
    one only has its description refreshed - its status and lock are never
    touched here, so a sync can't disturb an agent mid-task. Returns None when
    the item is new, otherwise the item as it was before the refresh.
    `new` holds fields that are stored with a new item, in the write that creates
    it, and that a refresh leaves as they are."""
    key = _item_key(project_id, item_id)
    priority = fields.get("priority", 5)
    existing = get_item(project_id, item_id)
    if existing is None:
        now = _iso()
        item = _stored({
            **(new or {}), **fields, **key, "project_id": project_id, "item_id": str(item_id), "kind": fields.get("kind", "task"),
            "status": READY, "gsi1pk": f"STATUS#{READY}", "gsi1sk": _sort_key(priority, now, item_id),
            "priority": priority, "attempts": 0, "fence": 0, "created_at": now, "updated_at": now,
        })
        try:
            table().put_item(Item=item, ConditionExpression="attribute_not_exists(pk)")
            return None
        except ClientError as exc:
            if not _lost(exc):
                raise
            existing = get_item(project_id, item_id) or {}

    refreshed = {k: v for k, v in fields.items() if k != "kind" and v is not None}
    refreshed["gsi1sk"] = _sort_key(priority, existing.get("created_at", _iso()), item_id)
    _update(key, refreshed, condition="attribute_exists(pk)")
    # Whether an issue is a PRD or a task can only change before work starts.
    if fields.get("kind") and fields["kind"] != existing.get("kind"):
        _update(key, {"kind": fields["kind"]}, condition="#st = :ready AND attribute_not_exists(lock_owner)",
                names={"#st": "status"}, values={":ready": READY})
    return existing


def claim_item(project_id: str, item_id: str, owner: str, ttl: int | None = None, *,
               slot: int | None = None) -> dict | None:
    """Atomically lock a READY item for `owner`. Returns the locked item
    (carrying the new `fence`), or None if another agent got there first.
    `slot` is the agent slot `owner` took for this item: it is recorded on the item in the
    same write, so whoever stops the agent can free it. Without it no `slot` is written."""
    now = int(time.time())
    sets = {"status": CLAIMED, "gsi1pk": f"STATUS#{CLAIMED}", "lock_owner": owner, "session_id": owner,
            "lock_expires": now + (ttl or config.LOCK_TTL_SECONDS), "claimed_at": _iso(now), "updated_at": _iso(now),
            "phase": "starting"}
    if slot is not None:
        sets["slot"] = slot
    return _update(
        _item_key(project_id, item_id),
        sets,
        adds={"fence": 1, "attempts": 1},
        removes=("error",),
        condition="#st = :ready AND (attribute_not_exists(lock_owner) OR lock_expires < :now)",
        names={"#st": "status"}, values={":ready": READY, ":now": now},
    )


_OWNED = "lock_owner = :owner AND fence = :fence"


def renew_lock(project_id: str, item_id: str, owner: str, fence: int, ttl: int | None = None) -> bool:
    """Extend our lease. False means we no longer own the item and must stop."""
    return _update(
        _item_key(project_id, item_id), {"lock_expires": int(time.time()) + (ttl or config.LOCK_TTL_SECONDS)},
        condition=_OWNED, values={":owner": owner, ":fence": fence},
    ) is not None


def update_locked(project_id: str, item_id: str, owner: str, fence: int, status: str | None = None,
                  release: bool = False, **attrs) -> bool:
    """Write to an item we hold. Fails (returns False) if we lost the lock,
    which is the signal to stop working and publish nothing."""
    sets = {**attrs, "updated_at": _iso()}
    if status:
        sets.update({"status": status, "gsi1pk": f"STATUS#{status}"})
    return _update(
        _item_key(project_id, item_id), sets, removes=("lock_owner", "lock_expires") if release else (),
        condition=_OWNED, values={":owner": owner, ":fence": fence},
    ) is not None


def _without_phase(removes: tuple, attrs: dict) -> tuple:
    """`removes` plus `phase`, for a status change made by something other than the sandbox
    holding the item: the phase that sandbox left behind says nothing about the new status.
    A caller that sets `phase` in the same write keeps it."""
    if "phase" in attrs or "phase" in removes:
        return tuple(removes)
    return (*removes, "phase")


def update_unlocked(project_id: str, item_id: str, expect: tuple, status: str | None = None,
                    removes: tuple = (), **attrs) -> bool:
    """Move an item nobody is working on (e.g. IN_REVIEW -> DONE on merge).
    Only applies when the item is in one of `expect` and holds no live lock.
    A write that sets `status` also removes `phase`, which described the agent's last run."""
    now = int(time.time())
    names = {"#st": "status"}
    values = {f":e{i}": s for i, s in enumerate(expect)}
    values[":now"] = now
    sets = {**attrs, "updated_at": _iso(now)}
    if status:
        sets.update({"status": status, "gsi1pk": f"STATUS#{status}"})
        removes = _without_phase(removes, attrs)
    return _update(
        _item_key(project_id, item_id), sets, removes=removes,
        condition=f"#st IN ({', '.join(f':e{i}' for i in range(len(expect)))}) "
                  "AND (attribute_not_exists(lock_owner) OR lock_expires < :now)",
        names=names, values=values,
    ) is not None


def expire_lock(item: dict, status: str, error: str) -> bool:
    """Take an item away from a worker whose lease has run out. Conditional on
    the lease still being the expired one we saw, so a worker that renewed in
    the meantime keeps its item."""
    now = int(time.time())
    return _update(
        _item_key(item["project_id"], item["item_id"]),
        {"status": status, "gsi1pk": f"STATUS#{status}", "error": error, "updated_at": _iso(now)},
        removes=("lock_owner", "lock_expires", "phase"),
        condition="lock_owner = :owner AND fence = :fence AND lock_expires < :now",
        values={":owner": item.get("lock_owner", ""), ":fence": item.get("fence", 0), ":now": now},
    ) is not None


def revoke_lock(item: dict, status: str, **attrs) -> bool:
    """Take an item away from the agent working on it, on a person's say-so. The agent finds
    out the next time it renews its lease or saves, and stops without publishing anything.
    Conditional on the agent we saw still being the owner. `attrs` are set in the same write."""
    return _update(
        _item_key(item["project_id"], item["item_id"]),
        {**attrs, "status": status, "gsi1pk": f"STATUS#{status}", "updated_at": _iso()},
        removes=_without_phase(("lock_owner", "lock_expires"), attrs),
        condition=_OWNED, values={":owner": item.get("lock_owner", ""), ":fence": item.get("fence", 0)},
    ) is not None


# ---- finished sandboxes ------------------------------------------------------

def session_finished(session_id: str) -> None:
    """Note that a sandbox is done, so the next tick can shut it down instead
    of leaving it to idle out."""
    table().put_item(Item={"pk": "SESSIONS", "sk": session_id, "ttl": int(time.time()) + 86400})


def finished_sessions() -> list[str]:
    return [s["sk"] for s in _query_all(KeyConditionExpression=Key("pk").eq("SESSIONS"))]


def forget_session(session_id: str) -> None:
    table().delete_item(Key={"pk": "SESSIONS", "sk": session_id})


# ---- concurrency slots -----------------------------------------------------

def acquire_slot(project_id: str, limit: int, owner: str, ttl: int | None = None) -> int | None:
    """Take one of the project's `limit` agent slots, or None if all are in
    use. Slots are leases like item locks, so a crashed agent's slot frees
    itself."""
    now = int(time.time())
    for n in range(limit):
        try:
            table().put_item(
                Item={"pk": f"SLOTS#{project_id}", "sk": f"{n:03d}", "lock_owner": owner,
                      "lock_expires": now + (ttl or config.LOCK_TTL_SECONDS)},
                ConditionExpression="attribute_not_exists(pk) OR lock_expires < :now",
                ExpressionAttributeValues={":now": now},
            )
            return n
        except ClientError as exc:
            if not _lost(exc):
                raise
    return None


def renew_slot(project_id: str, slot: int, owner: str, ttl: int | None = None) -> bool:
    return _update(
        {"pk": f"SLOTS#{project_id}", "sk": f"{slot:03d}"},
        {"lock_expires": int(time.time()) + (ttl or config.LOCK_TTL_SECONDS)},
        condition="lock_owner = :owner", values={":owner": owner},
    ) is not None


def release_slot(project_id: str, slot: int, owner: str) -> None:
    try:
        table().delete_item(
            Key={"pk": f"SLOTS#{project_id}", "sk": f"{slot:03d}"},
            ConditionExpression="lock_owner = :owner", ExpressionAttributeValues={":owner": owner},
        )
    except ClientError as exc:
        if not _lost(exc):
            raise


def busy_slots(project_id: str) -> int:
    now = int(time.time())
    return sum(1 for s in _query_all(KeyConditionExpression=Key("pk").eq(f"SLOTS#{project_id}"))
               if s.get("lock_expires", 0) >= now)


# ---- pull request lookup ---------------------------------------------------

def link_pr(project_id: str, pr_number: int, item_id: str) -> None:
    table().put_item(Item={"pk": f"PRS#{project_id}", "sk": str(pr_number), "item_id": str(item_id)})


def item_for_pr(project_id: str, pr_number: int) -> dict | None:
    link = table().get_item(Key={"pk": f"PRS#{project_id}", "sk": str(pr_number)}).get("Item")
    return get_item(project_id, link["item_id"]) if link else None


# ---- remembered check results ------------------------------------------------

def put_baseline(project_id: str, key: str, entry: dict, ttl_seconds: int) -> None:
    """Remember what a project's checks do on one exact state of its code (agent/baseline.py).
    Last write wins: two sandboxes on the same code are writing the same answer."""
    now = time.time()
    table().put_item(Item=_stored({**entry, "pk": f"BASELINE#{project_id}", "sk": key, "at": _iso(now), "stored": int(now),
                                   "ttl": int(now) + ttl_seconds}))


def get_baseline(project_id: str, key: str) -> dict | None:
    item = table().get_item(Key={"pk": f"BASELINE#{project_id}", "sk": key}).get("Item")
    # DynamoDB removes expired items when it gets to them, which can be days late.
    return _plain(item) if item and item.get("ttl", 0) > time.time() else None


# ---- audit trail -----------------------------------------------------------

def add_event(project_id: str, item_id: str, kind: str, message: str, **data) -> None:
    now = time.time()
    table().put_item(Item=_stored({
        "pk": f"EVENTS#{project_id}#{item_id}", "sk": f"{_iso(now)}#{uuid.uuid4().hex[:8]}",
        "kind": kind, "message": message[:2000], "data": data or None, "at": _iso(now),
        "ttl": int(now) + config.EVENT_TTL_DAYS * 86400,
    }))


def list_events(project_id: str, item_id: str) -> list[dict]:
    return _query_all(KeyConditionExpression=Key("pk").eq(f"EVENTS#{project_id}#{item_id}"))
