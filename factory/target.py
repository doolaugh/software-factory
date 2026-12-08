"""The branch an item's work is based on and merged into.

A project's work targets its `base_branch`. One issue can target another branch
with a tracker label `base:<branch>`, e.g. `base:try-x`. This module reads that
label and answers which branch an item targets; it calls nothing, so it runs
the same in Lambda, in the sandbox and in the desktop app.

The item fields the feature uses:

- `target_branch`: stored on an item only when its issue carries one valid
  `base:` label whose branch differs from the project's `base_branch`. Absent
  otherwise, so an unlabelled item stores exactly what it did before there were
  target labels. Read it with `of`, never directly.
- `target_error`: the reason from `read`, stored only while an unstarted item's
  labels are bad (several `base:` labels, or one that names no valid branch).
- `landed_on`: on a DONE item, the other branches its merged work is known to
  have reached.
"""

from .config import project_setting

PREFIX = "base:"
MAX_LENGTH = 200   # git has no limit of its own; a ref is a file name, and this leaves room for refs/remotes/origin/

_FORBIDDEN = set(" ~^:?*[\\")


def label(branch: str) -> str:
    return f"{PREFIX}{branch}"


def valid(name) -> bool:
    """Whether `name` is an acceptable git branch name: the rules of
    `git check-ref-format --branch`, written out because the factory's Lambda
    has no git binary."""
    if not isinstance(name, str) or not name or len(name) > MAX_LENGTH:
        return False
    if name.startswith("-") or name in ("@", "HEAD"):   # a leading "-" would be read as an option by `git clone --branch`
        return False
    if any(ord(c) < 32 or ord(c) == 127 or c in _FORBIDDEN for c in name):
        return False
    if ".." in name or "@{" in name or name.endswith("."):
        return False
    # An empty component is a leading or trailing "/", or "//".
    return not any(not part or part.startswith(".") or part.endswith(".lock") for part in name.split("/"))


def read(labels) -> tuple[str | None, str]:
    """The branch an issue's labels ask for, as (branch, reason).

    No `base:` label gives (None, ""), and one naming a valid branch gives
    (branch, ""). Labels that can't be followed give (None, reason), where the
    reason is a short sentence to show on the item's card."""
    names = []
    for text in labels or ():
        if isinstance(text, str) and text.startswith(PREFIX):
            name = text[len(PREFIX):].strip()
            if name not in names:            # the same label twice is one label
                names.append(name)
    if not names:
        return None, ""
    if len(names) > 1:
        count = {2: "two", 3: "three"}.get(len(names), len(names))
        return None, f"It has {count} target labels ({', '.join(label(n) for n in names)}). Keep one."
    if not valid(names[0]):
        return None, f"`{label(names[0])}` does not name a valid git branch."
    return names[0], ""


def of(project: dict, item: dict) -> str:
    """The branch `item` targets: its own, or the project's base branch."""
    return item.get("target_branch") or project_setting(project, "base_branch")
