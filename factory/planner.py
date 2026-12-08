"""Turn a planned PRD into tracker issues.

The planning agent (agent/factory_run.py) explores the repo and proposes a
list of tasks. This module is the non-AI half: check the plan is usable, then
file one issue per task in dependency order, each linked in the tracker to the
issues it waits for.

A sub-task with dependencies is filed in the order create, link, then label
(`filing.file_issue`): the label that hands it over - the trigger label with
`auto_approve_plans`, otherwise the proposed label - goes on only once every
link is set, so nothing can pick it up before the links exist. One whose link
could not be set stays filed with neither label; `create_issues` returns it
with the reason, and the caller records it so that releasing the plan leaves
it alone until a person has linked and labelled it in the tracker.

Dependencies are those tracker links and nothing else: the sync reads them
from the tracker, so a description (`task_body`) carries no line for them. It
ends with `Part of` the PRD, which is also the issue's parent in the tracker.

A task:
    {"key": "api", "title": "...", "description": "...",
     "acceptance_criteria": ["..."], "depends_on": ["schema"],
     "files": ["src/api.py"], "size": "S" | "M" | "L"}
"""

from . import board, filing
from .config import project_setting

SIZES = ("S", "M", "L")


def validate(tasks, max_tasks: int) -> list[str]:
    """Problems that make a plan unusable; empty when it's fine."""
    if not isinstance(tasks, list) or not tasks:
        return ["the plan must be a non-empty list of tasks"]
    errors = []
    if len(tasks) > max_tasks:
        errors.append(f"the plan has {len(tasks)} tasks; the limit is {max_tasks} - merge the smallest ones")
    keys: set[str] = set()
    for i, task in enumerate(tasks):
        if not isinstance(task, dict):
            errors.append(f"task {i + 1} is not an object")
            continue
        key = task.get("key")
        name = f"task '{key}'" if key else f"task {i + 1}"
        if not isinstance(key, str) or not key.strip():
            errors.append(f"task {i + 1} needs a short unique 'key'")
        elif key in keys:
            errors.append(f"key '{key}' is used by more than one task")
        else:
            keys.add(key)
        for field in ("title", "description"):
            if not isinstance(task.get(field), str) or not task[field].strip():
                errors.append(f"{name} needs a non-empty '{field}'")
        criteria = task.get("acceptance_criteria")
        if not isinstance(criteria, list) or not criteria or not all(isinstance(c, str) and c.strip() for c in criteria):
            errors.append(f"{name} needs 'acceptance_criteria': a list of checkable statements")
        if task.get("size") not in (None, *SIZES):
            errors.append(f"{name} has size '{task.get('size')}'; use one of {', '.join(SIZES)}")
    for task in tasks:
        if not isinstance(task, dict):
            continue
        deps = task.get("depends_on") or []
        if not isinstance(deps, list):
            errors.append(f"task '{task.get('key')}' has a 'depends_on' that isn't a list of keys")
            continue
        for dep in deps:
            if dep == task.get("key"):
                errors.append(f"task '{dep}' depends on itself")
            elif dep not in keys:
                errors.append(f"task '{task.get('key')}' depends on unknown key '{dep}'")
    if not errors and ordered(tasks) is None:
        errors.append("the tasks' depends_on form a cycle; no task in a cycle could ever start")
    return errors


def ordered(tasks: list[dict]) -> list[dict] | None:
    """Tasks with every dependency before its dependents; None on a cycle."""
    by_key = {t["key"]: t for t in tasks}
    result, state = [], {}

    def visit(key: str) -> bool:
        if state.get(key) == "done":
            return True
        if state.get(key) == "visiting":
            return False
        state[key] = "visiting"
        for dep in by_key[key].get("depends_on") or []:
            if not visit(dep):
                return False
        state[key] = "done"
        result.append(by_key[key])
        return True

    return result if all(visit(t["key"]) for t in tasks) else None


def task_body(task: dict, prd_ref: str) -> str:
    parts = [task["description"].strip(), "", "### Acceptance criteria"]
    parts += [f"- [ ] {c.strip()}" for c in task["acceptance_criteria"]]
    if task.get("files"):
        parts += ["", "### Likely files"] + [f"- `{f}`" for f in task["files"]]
    parts.append("")
    parts.append(f"Part of {prd_ref}" + (f" · size {task['size']}" if task.get("size") else ""))
    return "\n".join(parts)


def create_issues(project: dict, prd_id: str, tasks: list[dict], tracker, created: dict, checkpoint, on_held=None,
                  labels=()) -> list:
    """File an issue per task, linked in the tracker to the issues it waits for and only then
    labelled. `created` maps task key -> issue id for tasks already filed by an earlier attempt;
    `checkpoint(created)` is called after each new issue, once it has been linked and labelled, so
    a crash here never duplicates issues on retry and a retry never skips one left half-linked.
    `labels` are ordinary labels every issue filed here is created with, such as the PRD's own
    `base:<branch>` label; an issue an earlier attempt filed is left as it is.

    Returns the sub-tasks that were filed and not handed over, as `filing.Filed`: `issue.id` is
    the sub-task, `failed` maps each blocking id it could not be linked to onto the reason, and
    `refused` says why the label was not added when every link was set. Such a sub-task carries
    neither the trigger label nor the proposed one. `on_held(filed)` is called with each as it
    happens, before the checkpoint for its issue, so a caller can save both together."""
    auto = project_setting(project, "auto_approve_plans")
    hand_over = project_setting(project, "trigger_label") if auto else board.PROPOSED
    held = []
    for task in ordered(tasks):
        if task["key"] in created:
            continue
        deps = [created[d] for d in task.get("depends_on") or []]
        filed = filing.file_issue(tracker, task["title"].strip(), task_body(task, tracker.ref(prd_id)), list(labels),
                                  hand_over=hand_over, deps=deps, parent_id=prd_id)
        created[task["key"]] = filed.issue.id
        if not filed.handed_over:
            held.append(filed)
            if on_held:
                on_held(filed)
        checkpoint(created)
    return held


def why_held(filed, tracker) -> str:
    """Why a sub-task `create_issues` filed was not handed over, in a sentence's worth."""
    if filed.failed:
        return "not linked to " + ", ".join(f"{tracker.ref(blocking_id)} ({reason})" for blocking_id, reason in filed.failed.items())
    return f"the tracker refused its label ({filed.refused})"


def summary_comment(project: dict, tasks: list[dict], created: dict, tracker, held: dict | None = None) -> str:
    """The comment left on the PRD. `held` maps the issue id of each sub-task that was not handed
    over onto the reason (`why_held`)."""
    auto = project_setting(project, "auto_approve_plans")
    trigger = project_setting(project, "trigger_label")
    held = held or {}
    lines = [f"The factory planned this into {len(tasks)} tasks:", ""]
    for task in ordered(tasks):
        deps = ", ".join(tracker.ref(created[d]) for d in task.get("depends_on") or [])
        lines.append(f"- [ ] {tracker.ref(created[task['key']])} {task['title'].strip()}"
                     + (f" (after {deps})" if deps else ""))
    lines.append("")
    if auto:
        lines.append(f"Agents will pick {'the others' if held else 'these'} up in dependency order.")
    else:
        they = "The others are" if held else "They're"
        lines.append(f"{they} labelled `{board.PROPOSED}` and won't start until approved. Edit or close any you "
                     f"disagree with, then comment `/factory approve` here to release them all, or add the "
                     f"`{trigger}` label to individual tasks.")
    if held:
        lines += ["", f"Not handed over: filed with neither the `{trigger}` label nor `{board.PROPOSED}`, so no agent starts them."]
        lines += [f"- {tracker.ref(issue_id)}: {why}" for issue_id, why in held.items()]
        lines += ["", f"Once each is linked in the tracker to the issues it waits for, add the `{trigger}` label there to start it."]
    return "\n".join(lines)
