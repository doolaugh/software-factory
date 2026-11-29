"""What the factory needs from an issue tracker.

An adapter is a handful of methods: list the issues waiting for an agent,
read one, comment, label, and create (for sub-tasks planned from a PRD).
Where the tracker links issues that wait for each other, it also reads
those dependency links and sets them (`can_depend`).
Everything else - locking, scheduling, retries - lives in the factory's own
store, so adding a tracker means implementing this class and registering it
in trackers/__init__.py.
"""

import re
from dataclasses import dataclass, field


@dataclass
class Issue:
    id: str                   # how the tracker names it: "42", "ENG-42"
    title: str
    body: str
    url: str
    labels: list[str] = field(default_factory=list)
    open: bool = True
    priority: int | None = None   # 0 (most urgent) .. 9, None when the tracker doesn't say
    pull_request: bool = False    # GitHub numbers pull requests with its issues and reads one as an issue: this is one
    blockers: list["Issue"] | None = None   # the issues this one waits for, when the read that produced it carried them; None: ask the tracker


class DependencyError(RuntimeError):
    """A dependency link couldn't be made. The message is the reason, for a person to read."""


class Tracker:
    kind = ""

    def __init__(self, project: dict, credentials: dict):
        self.project = project
        self.settings = project.get("tracker") or {}
        self.credentials = credentials

    def list_issues(self, label: str) -> list[Issue]:
        """Open issues carrying `label`."""
        raise NotImplementedError

    def get_issue(self, issue_id: str) -> Issue | None:
        raise NotImplementedError

    def comment(self, issue_id: str, text: str) -> None:
        raise NotImplementedError

    def add_label(self, issue_id: str, label: str) -> None:
        raise NotImplementedError

    def remove_label(self, issue_id: str, label: str) -> None:
        raise NotImplementedError

    def create_issue(self, title: str, body: str, labels: list[str], parent_id: str | None = None) -> Issue:
        raise NotImplementedError

    def close_issue(self, issue_id: str, completed: bool = False) -> None:
        """Close the issue: as done when `completed`, otherwise as not wanted
        ("won't do"). Optional - trackers that can do it set `can_close`."""
        raise NotImplementedError(f"Closing issues isn't supported for {self.kind or 'this tracker'}; close it there.")

    can_close = False

    def blocked_by(self, issue: Issue) -> list[Issue]:
        """The issues `issue` waits for according to the tracker's own dependency
        links, open or closed, each with its id, title, url and open. It takes
        the issue as it was read, so an adapter can use what a listing already
        carried instead of asking again."""
        return issue.blockers or []

    def add_dependency(self, issue_id: str, blocking_id: str) -> None:
        """Make `issue_id` wait for `blocking_id`. Already linked is success.
        Raises DependencyError with the reason when it can't: the tracker has no
        dependency links, the credentials may not set them, there is no such
        blocking issue. Optional - trackers that can do it set `can_depend`."""
        raise DependencyError(f"{self.kind or 'this tracker'} doesn't support dependencies")

    can_depend = False

    def list_backlog(self, label: str, limit: int | None = 100) -> list[Issue] | None:
        """Open issues that do NOT carry `label`: work nobody has handed to the
        agents yet, newest first. At most `limit` of them; None is every one.
        Optional - returning None means this tracker can't be browsed."""
        return None

    def ref(self, issue_id: str) -> str:
        """How this issue is written in text ("#42", "ENG-42")."""
        return str(issue_id)

    def closing_note(self, issue_id: str, url: str) -> str:
        """The line a pull request carries to point back at the issue."""
        return f"Resolves {self.ref(issue_id)} ({url})" if url else f"Resolves {self.ref(issue_id)}"


_DEP_LINE = re.compile(r"(?:depends\s+on|blocked\s+by)\s*:?\s*([^\n]+)", re.IGNORECASE)
_REF = re.compile(r"#(\d+)\b|\b([A-Z][A-Z0-9]+-\d+)\b")
_PRIORITY_LABELS = {
    "p0": 0, "critical": 0, "urgent": 0, "p1": 2, "high": 2, "p2": 5, "medium": 5, "p3": 8, "low": 8,
}


def parse_deps(body: str) -> list[str]:
    """Issue ids named on "Depends on ..." / "Blocked by ..." lines."""
    deps: list[str] = []
    for line in _DEP_LINE.findall(body or ""):
        for number, key in _REF.findall(line):
            ref = number or key
            if ref not in deps:
                deps.append(ref)
    return deps


def priority_from_labels(labels: list[str]) -> int | None:
    for label in labels:
        name = label.lower().replace("priority:", "").replace("priority/", "").strip()
        if name in _PRIORITY_LABELS:
            return _PRIORITY_LABELS[name]
    return None
