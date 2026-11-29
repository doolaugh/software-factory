"""The one-time conversion of stored dependencies into the tracker's own links.

Until now an item's `deps` came from "Depends on ..." lines in its issue's description. Once
per project, what is stored is written to the tracker as dependency links, so that an issue
which waits today because of such a line still waits when descriptions are no longer read.
Descriptions themselves are never rewritten.
"""

import time

from . import store, trackers
from .trackers import DependencyError

MARKER = "deps_linked_at"      # on the project record: when its conversion completed


def link_stored_deps(project: dict, tracker=None) -> dict:
    """Write the dependencies stored on the project's unfinished items to the tracker as links.
    Runs once per project: when it completes it sets `deps_linked_at` on the project, and with
    that set it does nothing, so a link a person removes afterwards stays removed.

    A dependency that is already linked is left alone, and one that is already finished by the
    dispatcher's rule (its item is DONE, or it has no item and the tracker has no such open
    issue) is skipped: it holds nothing today. A link the tracker refuses (DependencyError) is
    recorded in the item's history, and a READY item is taken back from the agents so that it
    cannot start early. Any other error is raised and the project stays unmarked: the next call
    starts over, finding the links already written. Returns counts for logging."""
    counts = {"linked": 0, "failed": 0, "cancelled": 0}
    pid = project["id"]
    fresh = store.get_project(pid)     # the dict passed in may predate the conversion
    if not fresh or fresh.get(MARKER):
        return counts
    tracker = tracker or trackers.for_project(fresh)
    items = store.list_items(pid)
    status = {i["item_id"]: i["status"] for i in items}
    finished: dict[str, bool] = {}

    def holds(dep: str) -> bool:
        """Whether `dep` keeps an item waiting today, as the dispatcher decides it."""
        if dep in status:
            return status[dep] != store.DONE
        if dep not in finished:
            issue = tracker.get_issue(dep)
            finished[dep] = issue is None or not issue.open
        return not finished[dep]

    for item in items:
        if item["status"] == store.DONE:
            continue
        item_id = item["item_id"]
        waiting = [dep for dep in (str(d) for d in item.get("deps") or []) if holds(dep)]
        if not waiting:
            continue
        issue = tracker.get_issue(item_id)
        if issue is None:      # nothing to put a link on; a sync finishes an item whose issue is gone
            continue
        linked = {blocker.id for blocker in tracker.blocked_by(issue) if blocker}
        refused = []
        for dep in waiting:
            if dep in linked:
                continue
            try:
                tracker.add_dependency(item_id, dep)
                counts["linked"] += 1
            except DependencyError as exc:
                reason = str(exc)[:300] or type(exc).__name__
                refused.append(dep)
                counts["failed"] += 1
                # A conversion that was cut short runs again: say it once per dependency and reason.
                if not any(e.get("kind") == "link_failed" and (e.get("data") or {}).get("dependency") == dep
                           and (e.get("data") or {}).get("reason") == reason for e in store.list_events(pid, item_id)):
                    store.add_event(pid, item_id, "link_failed",
                                    f"couldn't link this to {tracker.ref(dep)}, which it waits for, in the tracker ({reason})",
                                    dependency=dep, reason=reason)
        if refused and item["status"] == store.READY:
            from . import sync     # here, not at the top: factory/sync.py imports this module
            names = ", ".join(tracker.ref(dep) for dep in refused)
            if sync.cancel(fresh, item_id, f"taken back from the agents: it waits for {names}, and that couldn't be linked "
                                           "in the tracker. Link them there, then queue it again"):
                counts["cancelled"] += 1

    store.update_project(pid, **{MARKER: int(time.time())})
    return counts
