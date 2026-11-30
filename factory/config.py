"""Names and limits shared by every part of the factory.

Everything is read from the environment so the same code runs in Lambda, in
the sandbox, in tests, and from the CLI.
"""

import os

TABLE_NAME = os.environ.get("FACTORY_TABLE", "cloudagent-factory")
BUCKET_NAME = os.environ.get("FACTORY_BUCKET", "")
# FACTORY_REGION is set explicitly on the sandbox runtime by deploy/create_runtime.py,
# so the sandbox doesn't depend on the platform exporting AWS_REGION.
REGION = (os.environ.get("FACTORY_REGION") or os.environ.get("AWS_REGION")
          or os.environ.get("AWS_DEFAULT_REGION") or "us-west-2")
METRIC_NAMESPACE = "CloudAgent/Factory"

# A worker holds an item only while it keeps renewing its lease. If the sandbox
# dies, the lease runs out after LOCK_TTL_SECONDS and the item is handed to
# another agent. Renewal happens every LOCK_RENEW_SECONDS, so a worker has to
# miss several renewals in a row before it loses the item.
LOCK_TTL_SECONDS = int(os.environ.get("FACTORY_LOCK_TTL_SECONDS", "300"))
LOCK_RENEW_SECONDS = int(os.environ.get("FACTORY_LOCK_RENEW_SECONDS", "60"))

# Per-project defaults; a project's own config overrides each of them.
DEFAULTS = {
    "base_branch": "main",
    "trigger_label": "factory",      # only issues with this label are picked up
    "prd_label": "prd",              # ...and these are planned instead of coded
    "max_agents": 3,                 # sandboxes working this project at once
    "max_attempts": 3,               # fresh sandboxes tried before giving up
    "max_fix_iterations": 5,         # check -> fix rounds inside one sandbox
    "max_review_rounds": 2,          # reviewer -> fix rounds
    "max_rework_rounds": 3,          # times a PR is reopened for review / CI feedback
    "max_tokens": 4_000_000,         # input + output tokens per attempt
    "wind_down_turns": 30,           # model calls' worth of budget kept back for landing a smaller change; 0 = never wind down
    "max_plan_tasks": 20,
    "check_timeout_seconds": 900,
    "poll_seconds": 120,
    "auto_approve_plans": False,     # start planned sub-tasks without a human
    "review": True,
    "approve_before_pr": False,      # a person reads the diff and opens the pull request
    "resolve_conflicts": True,       # send a conflicted pull request back to an agent
    "auto_merge": False,             # merge a finished pull request without waiting for a person
    "cache_dependencies": True,      # restore a project's installed dependencies from S3 instead of installing them on every run
    "monthly_token_budget": None,    # tokens per calendar month (UTC); None = no limit. New work waits once it is spent
    "paused": False,
}

EVENT_TTL_DAYS = 90


def project_setting(project: dict, key: str):
    value = project.get(key)
    return DEFAULTS[key] if value is None else value


def token_budget(project: dict) -> int | None:
    """The project's monthly token limit, or None when it has no limit. No limit is
    stored as no value at all; a stored 0 is how "no cap" used to be written and
    still means that, so there is no such thing as a limit of zero."""
    return int(project_setting(project, "monthly_token_budget") or 0) or None
