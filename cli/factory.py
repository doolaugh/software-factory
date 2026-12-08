"""`cloudagent factory ...`: connect backlogs to the software factory and
watch or steer it.

    cloudagent factory project add web --repo https://github.com/acme/web --webhook
    cloudagent factory status
    cloudagent factory items web
    cloudagent factory show web 42
    cloudagent factory plan web 17          # treat issue 17 as a PRD and plan it
    cloudagent factory approve web 17       # release the planned sub-tasks
    cloudagent factory retry web 42
    cloudagent factory pause [web] / resume [web]
    cloudagent factory sync                 # don't wait for the next tick

These talk to the factory's DynamoDB table directly with your AWS
credentials; the table and bucket names come from the CloudFormation stack
that deploy/deploy.sh created.
"""

import calendar
import json
import os
import sys
import time

import boto3
from botocore.exceptions import ClientError

from factory import board, config, secrets, store, sync, trackers
from factory.config import DEFAULTS, project_setting
from factory.trackers.github import GitHub, repo_from_url

WEBHOOK_EVENTS = ["issues", "issue_dependencies", "issue_comment", "pull_request", "pull_request_review", "check_suite"]


def _fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    sys.exit(1)


def _connect(args) -> dict:
    """Point the factory package at the deployed stack; returns its outputs."""
    config.REGION = args.region
    try:
        stack = boto3.client("cloudformation", region_name=args.region).describe_stacks(StackName=args.stack)["Stacks"][0]
    except ClientError as exc:
        _fail(f"can't find the factory stack '{args.stack}' in {args.region} ({exc.response['Error']['Code']}). "
              "Deploy it with ./deploy/deploy.sh, or pass --stack / --region.")
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
    config.TABLE_NAME, config.BUCKET_NAME = outputs["TableName"], outputs.get("BucketName", "")
    os.environ.setdefault("GITHUB_TOKEN_SECRET_ID", stack_param(stack, "GitHubTokenSecretId") or "cloudagent/github-token")
    store.reset()
    return outputs


def stack_param(stack: dict, key: str) -> str | None:
    return next((p["ParameterValue"] for p in stack.get("Parameters", []) if p["ParameterKey"] == key), None)


def _project(project_id: str) -> dict:
    project = store.get_project(project_id)
    if not project:
        _fail(f"no project named '{project_id}' (see `cloudagent factory project list`)")
    return project


def _age(iso: str | None) -> str:
    if not iso:
        return "-"
    seconds = max(0, time.time() - calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")))
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{int(seconds // size)}{unit}"
    return f"{int(seconds)}s"


def _table(rows: list[list], headers: list[str]) -> None:
    rows = [[str(c) for c in row] for row in rows]
    widths = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    print("  ".join(h.ljust(w) for h, w in zip(headers, widths)))
    for row in rows:
        print("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())


# ---- projects --------------------------------------------------------------

def cmd_project_add(args) -> None:
    outputs = _connect(args)
    tracker = {"type": args.tracker}
    if args.tracker == "github" and args.tracker_repo:
        tracker["repo"] = args.tracker_repo
    if args.tracker == "jira":
        if not (args.jira_url and args.jira_project and args.tracker_secret):
            _fail("a jira tracker needs --jira-url, --jira-project and --tracker-secret")
        tracker.update(base_url=args.jira_url, project_key=args.jira_project)
    if args.tracker == "linear":
        if not (args.linear_team and args.tracker_secret):
            _fail("a linear tracker needs --linear-team and --tracker-secret")
        tracker["team_key"] = args.linear_team
    if args.tracker_secret:
        tracker["secret_id"] = args.tracker_secret

    existing = store.get_project(args.id) or {}
    project = {**existing, "id": args.id, "repo_url": args.repo, "base_branch": args.base_branch, "tracker": tracker,
               "max_agents": args.max_agents, "trigger_label": args.label, "auto_approve_plans": args.auto_approve_plans,
               "review": not args.no_review, "auto_merge": args.auto_merge or bool(existing.get("auto_merge"))}
    if args.model:
        project["model_id"] = args.model
    if args.check:
        project["checks"] = [{"name": c.split("=", 1)[0], "command": c.split("=", 1)[1]} for c in args.check if "=" in c]
        project["setup"] = args.setup or []
    store.put_project({k: v for k, v in project.items() if k not in ("pk", "sk")}, new=not existing)
    print(f"{'updated' if existing else 'added'} project '{args.id}' -> {args.repo} ({args.tracker} issues, "
          f"label '{args.label}', up to {args.max_agents} agents)")

    try:
        waiting = trackers.for_project(project).list_issues(args.label)
        print(f"tracker reachable: {len(waiting)} open issue(s) labelled '{args.label}' will be picked up on the next tick")
    except Exception as exc:  # noqa: BLE001
        print(f"warning: couldn't reach the tracker yet ({exc}). Check the secret and settings; the factory will keep trying.")

    url = outputs.get("WebhookUrl", "") + args.id
    if args.webhook:
        try:
            secret = secrets.get(outputs["WebhookSecretId"])
            GitHub(repo_from_url(args.repo), secrets.github_token(project)).call("POST", "/hooks", {
                "name": "web", "active": True, "events": WEBHOOK_EVENTS,
                "config": {"url": url, "content_type": "json", "secret": secret}})
            print(f"webhook created on {repo_from_url(args.repo)} -> {url}")
            return
        except Exception as exc:  # noqa: BLE001
            print(f"warning: couldn't create the webhook automatically ({exc}); the token may lack webhook admin rights.")
    print("\nWithout a webhook the factory polls for issues every couple of minutes, but it won't hear about reviews,\n"
          "CI failures or merges. To add one (repo Settings -> Webhooks), or re-run with --webhook:")
    print(f"  Payload URL:   {url}\n  Content type:  application/json\n"
          f"  Secret:        aws secretsmanager get-secret-value --secret-id {outputs.get('WebhookSecretId')} "
          f"--query SecretString --output text\n  Events:        {', '.join(WEBHOOK_EVENTS)}")


def cmd_project_list(args) -> None:
    _connect(args)
    rows = [[p["id"], p["repo_url"], (p.get("tracker") or {}).get("type", "github"), project_setting(p, "trigger_label"),
             project_setting(p, "max_agents"), "paused" if project_setting(p, "paused") else "active"]
            for p in store.list_projects()]
    if not rows:
        print("(no projects yet - see `cloudagent factory project add`)")
        return
    _table(rows, ["PROJECT", "REPO", "TRACKER", "LABEL", "AGENTS", "STATE"])


def cmd_project_remove(args) -> None:
    _connect(args)
    _project(args.id)
    active = [i for i in store.list_items(args.id) if i["status"] in store.ACTIVE]
    if active and not args.force:
        _fail(f"{len(active)} agent(s) are working on this project; pause it and let them finish, or pass --force")
    store.delete_project(args.id)
    print(f"removed project '{args.id}' (its items and history stay in the table; its agents stop being dispatched)")


# ---- watching --------------------------------------------------------------

# (item, by_id, base branch): every dependency that isn't finished, an item of the factory's or not, or is merged into another branch than the item's
_blocked_by = store.unfinished_deps


def cmd_status(args) -> None:
    outputs = _connect(args)
    paused = store.get_settings().get("paused")
    print(f"factory: {'PAUSED' if paused else 'running'}   table: {config.TABLE_NAME}   webhooks: {outputs.get('WebhookUrl')}<project>")
    projects = store.list_projects()
    if not projects:
        print("(no projects yet - see `cloudagent factory project add`)")
        return
    rows, working = [], []
    for p in projects:
        items = store.list_items(p["id"])
        count = {s: sum(1 for i in items if i["status"] == s) for s in store.ALL_STATUSES}
        rows.append([p["id"] + (" (paused)" if project_setting(p, "paused") else ""),
                     f"{store.busy_slots(p['id'])}/{project_setting(p, 'max_agents')}", count[store.READY],
                     count[store.CLAIMED] + count[store.RUNNING], count[store.IN_REVIEW], count[store.PLANNED],
                     count[store.DONE], count[store.FAILED]])
        working += [[p["id"], i["item_id"], i.get("phase", "-"), i.get("attempts", 0), _age(i.get("claimed_at")),
                     (i.get("title") or "")[:60]] for i in items if i["status"] in store.ACTIVE]
    print()
    _table(rows, ["PROJECT", "AGENTS", "READY", "WORKING", "IN REVIEW", "PLANNED", "DONE", "FAILED"])
    if working:
        print("\nagents at work:")
        _table(working, ["PROJECT", "ITEM", "PHASE", "ATTEMPT", "FOR", "TITLE"])


def cmd_items(args) -> None:
    _connect(args)
    projects = [_project(args.project)] if args.project else store.list_projects()
    rows = []
    for p in projects:
        items = store.list_items(p["id"])
        by_id = {i["item_id"]: i for i in items}
        for i in sorted(items, key=lambda i: (store.ALL_STATUSES.index(i["status"]), i.get("gsi1sk", ""))):
            if args.status and i["status"] != args.status.upper():
                continue
            blocked = _blocked_by(i, by_id, project_setting(p, "base_branch")) if i["status"] == store.READY else []
            state = i["status"] + (f" (waiting on {', '.join(blocked)})" if blocked else "")
            rows.append([p["id"], i["item_id"], i.get("kind", "task"), state, i.get("phase", "-") if i["status"] in store.ACTIVE else "-",
                         i.get("attempts", 0), i.get("pr_url", "-"), (i.get("title") or "")[:50]])
    if not rows:
        print("(no items)")
        return
    _table(rows, ["PROJECT", "ITEM", "KIND", "STATUS", "PHASE", "TRIES", "PULL REQUEST", "TITLE"])


def cmd_show(args) -> None:
    _connect(args)
    _project(args.project)
    item = store.get_item(args.project, args.item)
    if not item:
        _fail(f"no item '{args.item}' in project '{args.project}'")
    print(f"{item.get('kind', 'task')} {item['item_id']}: {item.get('title')}\n  {item.get('url', '')}")
    # The status line carries the phase for a working item and how the item stands otherwise (store.item_state).
    shown = {**item, "status": store.item_state(item)}
    for label, key in (("status", "status"), ("attempts", "attempts"), ("waits for", "deps"),
                       ("branch", "branch"), ("pull request", "pr_url"), ("error", "error"), ("tokens", "tokens"),
                       ("locked by", "lock_owner"), ("sub-tasks", "plan_issues")):
        if shown.get(key) not in (None, "", [], {}):
            value = shown[key]
            print(f"  {label + ':':14}{json.dumps(value) if isinstance(value, (dict, list)) else value}")
    if item.get("lock_expires"):
        print(f"  {'lock expires:':14}in {int(item['lock_expires'] - time.time())}s (fence {item.get('fence')})")
    print("\nhistory:")
    for event in store.list_events(args.project, args.item):
        print(f"  {event.get('at', '')}  {event.get('kind', ''):10}  {event.get('message', '')}")
        if args.verbose and event.get("data"):
            print("      " + json.dumps(event["data"])[:2000])


def cmd_artifacts(args) -> None:
    _connect(args)
    if not config.BUCKET_NAME:
        _fail("the stack has no artifacts bucket")
    s3 = boto3.client("s3", region_name=args.region)
    prefix = f"runs/{args.project}/{args.item}/"
    objects = s3.list_objects_v2(Bucket=config.BUCKET_NAME, Prefix=prefix).get("Contents", [])
    if not objects:
        print("(no artifacts yet - they're uploaded when a run ends)")
        return
    for obj in objects:
        key = obj["Key"]
        if args.download:
            target = os.path.join(args.download, key[len(prefix):])
            os.makedirs(os.path.dirname(target), exist_ok=True)
            s3.download_file(config.BUCKET_NAME, key, target)
            print(f"saved {target}")
        else:
            print(f"s3://{config.BUCKET_NAME}/{key}  ({obj['Size']:,} bytes)")


# ---- steering --------------------------------------------------------------

def cmd_plan(args) -> None:
    _connect(args)
    project = _project(args.project)
    tracker = trackers.for_project(project)
    if not tracker.get_issue(args.issue):
        _fail(f"the tracker has no issue '{args.issue}'")
    tracker.add_label(args.issue, project_setting(project, "prd_label"))
    tracker.add_label(args.issue, project_setting(project, "trigger_label"))
    sync.sync_project(project, tracker)
    approve = "start automatically" if project_setting(project, "auto_approve_plans") else \
        f"wait for `cloudagent factory approve {args.project} {args.issue}`"
    print(f"issue {args.issue} is queued as a PRD. A planning agent will break it into sub-tasks, which will {approve}.")


def cmd_approve(args) -> None:
    _connect(args)
    project = _project(args.project)
    item = store.get_item(args.project, args.issue)
    if not item or item.get("status") != store.PLANNED:
        _fail(f"'{args.issue}' isn't a planned PRD (status: {item.get('status') if item else 'unknown'})")
    print(f"released {sync.approve_plan(project, item)} sub-tasks to the agents")


def cmd_retry(args) -> None:
    _connect(args)
    if not sync.requeue(_project(args.project), args.item, "retry requested from the CLI"):
        _fail("only FAILED or CANCELLED items can be retried (to change an open pull request, comment "
              "`/factory fix <instructions>` on it)")
    print(f"queued {args.item} again")


def cmd_cancel(args) -> None:
    _connect(args)
    project = _project(args.project)
    stopped = sync.stop(project, args.item, "stopped from the CLI")
    if not stopped:
        _fail("that item is already finished")
    print(f"cancelled {args.item}" + (" (its agent stops within a minute)" if stopped["was"] == "working" else ""))


def _set_paused(args, paused: bool) -> None:
    _connect(args)
    if args.project:
        _project(args.project)
        store.update_project(args.project, paused=paused)
        scope = f"project '{args.project}'"
    else:
        store.set_paused(paused)
        scope = "the factory"
    print(f"{scope} is {'paused: agents already working will finish, no new ones start' if paused else 'running'}")


def cmd_sync(args) -> None:
    outputs = _connect(args)
    response = boto3.client("lambda", region_name=args.region).invoke(FunctionName=outputs["TickFunctionName"])
    result = json.loads(response["Payload"].read() or "{}")
    if response.get("FunctionError"):
        _fail(f"the tick failed: {result.get('errorMessage', result)}")
    print(f"tick: reaped {result.get('reaped', 0)}, synced {result.get('synced', 0)} project(s), "
          f"started {result.get('started', 0)} agent(s)" + (" (factory is paused)" if result.get("paused") else ""))


def register(sub) -> None:
    factory = sub.add_parser("factory", help="the software factory: agents working a shared backlog")
    factory.add_argument("--region", default=os.environ.get("AWS_REGION", "us-west-2"))
    factory.add_argument("--stack", default=os.environ.get("FACTORY_STACK", "cloudagent-factory"))
    fsub = factory.add_subparsers(dest="factory_command", required=True)

    project = fsub.add_parser("project", help="connect a repo and its issue tracker").add_subparsers(dest="project_command", required=True)
    p = project.add_parser("add", help="add or update a project")
    p.add_argument("id", help="short name for the project, e.g. web")
    p.add_argument("--repo", required=True, help="GitHub repo the agents work in, e.g. https://github.com/org/repo")
    p.add_argument("--base-branch", default=DEFAULTS["base_branch"])
    p.add_argument("--tracker", choices=sorted(trackers.TRACKERS), default="github", help="where the issues live")
    p.add_argument("--tracker-repo", help="github: owner/name, if issues live in a different repo than the code")
    p.add_argument("--jira-url", help="jira: https://<site>.atlassian.net")
    p.add_argument("--jira-project", help="jira: project key, e.g. ENG")
    p.add_argument("--linear-team", help="linear: team key, e.g. ENG")
    p.add_argument("--tracker-secret", help="Secrets Manager id with the tracker's credentials (name it cloudagent/trackers/...)")
    p.add_argument("--label", default=DEFAULTS["trigger_label"], help="issues with this label are given to agents")
    p.add_argument("--max-agents", type=int, default=DEFAULTS["max_agents"], help="agents working this project at once")
    p.add_argument("--auto-approve-plans", action="store_true", help="start sub-tasks planned from a PRD without waiting for approval")
    p.add_argument("--no-review", action="store_true", help="skip the reviewer agent")
    p.add_argument("--auto-merge", action="store_true", help="merge each finished pull request without waiting for a person")
    p.add_argument("--model", help="Bedrock model id for this project's agents")
    p.add_argument("--check", action="append", help="a gate check as name=command (repeatable); overrides detection")
    p.add_argument("--setup", action="append", help="a setup command to run before the checks (repeatable; with --check)")
    p.add_argument("--webhook", action="store_true", help="create the GitHub webhook on the repo for you")
    p.set_defaults(func=cmd_project_add)
    project.add_parser("list", help="list projects").set_defaults(func=cmd_project_list)
    p = project.add_parser("remove", help="stop working a project")
    p.add_argument("id")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_project_remove)

    fsub.add_parser("status", help="what the factory is doing right now").set_defaults(func=cmd_status)
    p = fsub.add_parser("items", help="list work items")
    p.add_argument("project", nargs="?")
    p.add_argument("--status", help="only this status, e.g. failed")
    p.set_defaults(func=cmd_items)
    p = fsub.add_parser("show", help="one item's state and history")
    p.add_argument("project")
    p.add_argument("item")
    p.add_argument("-v", "--verbose", action="store_true", help="include each event's details (check results, findings)")
    p.set_defaults(func=cmd_show)
    p = fsub.add_parser("artifacts", help="a run's transcript, context pack, check output and diff")
    p.add_argument("project")
    p.add_argument("item")
    p.add_argument("--download", metavar="DIR", help="save them here instead of listing")
    p.set_defaults(func=cmd_artifacts)

    p = fsub.add_parser("plan", help="break a PRD issue into sub-tasks")
    p.add_argument("project")
    p.add_argument("issue")
    p.set_defaults(func=cmd_plan)
    p = fsub.add_parser("approve", help="release a planned PRD's sub-tasks to the agents")
    p.add_argument("project")
    p.add_argument("issue")
    p.set_defaults(func=cmd_approve)
    for name, func, text in (("retry", cmd_retry, "queue a failed or cancelled item again"),
                             ("cancel", cmd_cancel, "take an item out of the queue")):
        p = fsub.add_parser(name, help=text)
        p.add_argument("project")
        p.add_argument("item")
        p.set_defaults(func=func)
    for name, paused in (("pause", True), ("resume", False)):
        p = fsub.add_parser(name, help=f"{name} dispatching (one project, or everything)")
        p.add_argument("project", nargs="?")
        p.set_defaults(func=lambda a, paused=paused: _set_paused(a, paused))
    fsub.add_parser("sync", help="run a scheduler tick now").set_defaults(func=cmd_sync)
