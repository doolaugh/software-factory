"""File an issue that waits for others, in an order that cannot start it early.

The label that hands an issue to the agents is what the dispatcher acts on. If
that label is on the issue before its dependency links exist, the issue can be
picked up with nothing holding it. So an issue with dependencies is created
without that label, then linked, and labelled only once every link is set.
"""

from dataclasses import dataclass, field

from .trackers.base import DependencyError, Issue


@dataclass
class Filed:
    """What `file_issue` did. The issue exists whatever else is true here."""
    issue: Issue
    handed_over: bool = False                              # it carries the hand-over label
    linked: list[str] = field(default_factory=list)        # the blocking ids it now waits for
    failed: dict[str, str] = field(default_factory=dict)   # blocking id -> why that link could not be set
    refused: str = ""                                      # why the hand-over label could not be added, when the tracker refused it


def file_issue(tracker, title: str, body: str, labels, hand_over: str | None = None, deps=(),
               parent_id: str | None = None) -> Filed:
    """Create an issue, make it wait for each of `deps`, then hand it over.

    `labels` are ordinary labels (the PRD label, say). `hand_over` is the label
    that leads to the agents: the project's trigger label, or `board.PROPOSED`
    for planned work waiting to be approved. With no `deps` it is among the
    labels the issue is created with. With `deps` it is added last, and only
    when every link was set: an issue missing a link stays filed, without it,
    and `failed` says which links are missing and why. `body` goes to the
    tracker as given.

    Raises whatever `tracker.create_issue` raises: then there is no issue."""
    ordinary = [label for label in labels if label != hand_over]
    blocking_ids = list(dict.fromkeys(str(dep) for dep in deps))
    if not blocking_ids:
        issue = tracker.create_issue(title, body, [hand_over, *ordinary] if hand_over else ordinary, parent_id=parent_id)
        return Filed(issue, handed_over=bool(hand_over))

    filed = Filed(tracker.create_issue(title, body, ordinary, parent_id=parent_id))
    for blocking_id in blocking_ids:
        try:
            tracker.add_dependency(filed.issue.id, blocking_id)
        except DependencyError as exc:
            filed.failed[blocking_id] = str(exc)
        except Exception as exc:  # noqa: BLE001
            filed.failed[blocking_id] = f"{type(exc).__name__}: {exc}"
        else:
            filed.linked.append(blocking_id)
    if hand_over and not filed.failed:
        try:
            tracker.add_label(filed.issue.id, hand_over)
        except Exception as exc:  # noqa: BLE001
            filed.refused = f"{type(exc).__name__}: {exc}"
        else:
            filed.handed_over = True
    return filed
