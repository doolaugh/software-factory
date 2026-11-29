"""Keep the tracker's view of an issue in step with the factory's.

The DynamoDB item is the source of truth; labels and comments on the issue
are a courtesy to the people watching the board, so every call here is best
effort and never fails the work it reports on.
"""

from . import trackers

IN_PROGRESS = "factory:in-progress"
IN_REVIEW = "factory:in-review"
FAILED = "factory:failed"
PLANNED = "factory:planned"
PROPOSED = "factory:proposed"   # a planned sub-task waiting for a human to approve it
BLOCKED = "factory:blocked"     # a queued item held back by an issue it depends on (dispatch.py)
STATE_LABELS = (IN_PROGRESS, IN_REVIEW, FAILED, PLANNED, BLOCKED)
# The item field that says BLOCKED is on the issue, so the dispatcher only calls the tracker when
# that has to change. Whatever clears a queued item's state labels clears this in the same step.
BLOCKED_MARK = "blocked_label"


def reflect(project: dict, item_id: str, label: str | None = None, comment: str | None = None,
            previous: tuple = STATE_LABELS, tracker=None) -> None:
    """Swap the issue's factory state label for `label` (None clears it) and
    optionally leave a comment."""
    try:
        tracker = tracker or trackers.for_project(project)
    except Exception as exc:  # noqa: BLE001
        print(f"tracker unavailable for {project.get('id')}: {exc}")
        return
    steps = [(tracker.remove_label, (item_id, old)) for old in previous if old != label]
    if label:
        steps.append((tracker.add_label, (item_id, label)))
    if comment:
        steps.append((tracker.comment, (item_id, comment)))
    for call, args in steps:
        try:
            call(*args)
        except Exception as exc:  # noqa: BLE001
            print(f"tracker update skipped ({call.__name__} {args[:2]}): {exc}")


def set_label(project: dict, item_id: str, label: str, on: bool, tracker=None) -> bool:
    """Put `label` on the issue or take it off, leaving its other labels alone. Best effort like
    `reflect`. True when the tracker took it, for a caller that remembers what the issue carries."""
    try:
        tracker = tracker or trackers.for_project(project)
        (tracker.add_label if on else tracker.remove_label)(item_id, label)
    except Exception as exc:  # noqa: BLE001
        print(f"tracker update skipped ({'add' if on else 'remove'} {label} on {item_id}): {exc}")
        return False
    return True
