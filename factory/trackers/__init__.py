"""Issue tracker adapters. `for_project` returns the one a project uses."""

from .. import secrets
from .base import DependencyError, Issue, Tracker, parse_deps, priority_from_labels
from .github import GitHubTracker
from .jira import JiraTracker
from .linear import LinearTracker

TRACKERS = {t.kind: t for t in (GitHubTracker, JiraTracker, LinearTracker)}


def for_project(project: dict) -> Tracker:
    kind = (project.get("tracker") or {}).get("type", "github")
    if kind not in TRACKERS:
        raise ValueError(f"unknown tracker type '{kind}' (known: {', '.join(sorted(TRACKERS))})")
    return TRACKERS[kind](project, secrets.tracker_credentials(project))


__all__ = ["DependencyError", "Issue", "Tracker", "TRACKERS", "for_project", "parse_deps", "priority_from_labels"]
