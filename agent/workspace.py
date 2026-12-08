"""Repo checkout for the sandbox.

Every AgentCore Runtime session runs in its own dedicated, isolated microVM
(see docs.aws.amazon.com/bedrock-agentcore -> "Use isolated sessions for
agents"), so a single fixed workspace directory is naturally scoped to one
task - there's no risk of two tasks' checkouts colliding.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

from .secrets import get_github_token

WORKSPACE_ROOT = Path(os.environ.get("WORKSPACE_ROOT", "/app/workspace"))
RELATED_DIR = "related"          # sibling repos live in <workspace's parent>/related/<name>
MAX_RELATED = 8
# Names of the related repos this run may change (the project marked them "agents may change this").
writable_related: set[str] = set()
MAX_DIFF_CHARS = 200_000

# Set once per session by ensure_repo(); the branch the working branch forked from.
base_branch = "main"
# Whether that ensure_repo() call had to create base_branch on the remote, because it did not exist there.
base_created = False


def _run(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, check=check)


def _slugify(text: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    return slug[:max_len] or "task"


def _with_token(repo_url: str, token: str | None) -> str:
    if not token or not repo_url.startswith("https://"):
        return repo_url
    return repo_url.replace("https://", f"https://x-access-token:{token}@", 1)


def owner_repo(repo_url: str) -> tuple[str, str]:
    path = urlparse(repo_url).path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    owner, repo = path.split("/", 1)
    return owner, repo


def configure_git_identity() -> None:
    _run(["git", "config", "--global", "user.name", os.environ.get("GIT_AUTHOR_NAME", "AWS Software Factory")], check=False)
    _run(
        ["git", "config", "--global", "user.email", os.environ.get("GIT_AUTHOR_EMAIL", "cloudagent@users.noreply.github.com")],
        check=False,
    )
    _run(["git", "config", "--global", "init.defaultBranch", "main"], check=False)


def _clone_creating(authed_url: str, base: str, create_from: str) -> bool:
    """Clone a repo whose remote has no `base` branch yet: clone `create_from`, push its tip to the remote as
    `base`, and leave the checkout as a clone of `base` would be (on a local `base` that tracks `origin/base`,
    the only branch the remote fetches). True when this call created the branch. False when another sandbox
    created it in the meantime: the checkout then starts from the remote's tip, not from `create_from`'s."""
    _run(["git", "clone", "--branch", create_from, "--single-branch", authed_url, str(WORKSPACE_ROOT)])
    # The empty lease says "only if the remote has no such branch": a branch that appeared since the look is never
    # moved, not even fast-forwarded. --porcelain, to tell a new branch ("*") from one already at this commit ("=").
    pushed = _run(["git", "push", "--porcelain", f"--force-with-lease=refs/heads/{base}:", authed_url,
                   f"HEAD:refs/heads/{base}"], cwd=WORKSPACE_ROOT, check=False)
    _run(["git", "remote", "set-branches", "origin", base], cwd=WORKSPACE_ROOT)
    if _run(["git", "fetch", "origin", base], cwd=WORKSPACE_ROOT, check=False).returncode != 0:
        # Not there after all: the push was refused for another reason (no permission, a protected name).
        # No half-made checkout is left behind for a later call to take for a finished one.
        shutil.rmtree(WORKSPACE_ROOT, ignore_errors=True)
        token = get_github_token()
        message = (pushed.stderr or pushed.stdout).strip()
        raise RuntimeError(f"couldn't create branch {base} from {create_from}: "
                           + (message.replace(token, "***") if token else message))
    _run(["git", "checkout", "-q", "-b", base, f"origin/{base}"], cwd=WORKSPACE_ROOT)
    _run(["git", "branch", "-q", "-D", create_from], cwd=WORKSPACE_ROOT, check=False)
    _run(["git", "update-ref", "-d", f"refs/remotes/origin/{create_from}"], cwd=WORKSPACE_ROOT, check=False)
    _run(["git", "remote", "set-head", "origin", base], cwd=WORKSPACE_ROOT, check=False)
    return pushed.returncode == 0 and any(line.startswith("*") for line in pushed.stdout.splitlines())


def ensure_repo(repo_url: str, base: str, task: str, branch: str | None = None,
                resume_branch: str | None = None, keep_credentials: bool = True, *,
                create_from: str | None = None) -> Path:
    """Clone repo_url into WORKSPACE_ROOT and create a working branch.

    Safe to call more than once per session: if the workspace already has a
    checkout, it's reused as-is (this is what makes follow-up messages in the
    same session continue working on the same branch).

    Factory runs pass `branch` (the name to create), `resume_branch` (an
    earlier attempt's pushed branch to continue from, for rework), and
    keep_credentials=False, which leaves the token out of the checkout's
    remote so only the harness - via push() - can publish.

    With `create_from` (a branch other than `base`), a `base` the remote does
    not have is created there from `create_from`'s tip instead of failing the
    clone; `base_created` says whether that happened.
    """
    global base_branch, base_created
    base_branch, base_created = base, False
    WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    if (WORKSPACE_ROOT / ".git").exists():
        return WORKSPACE_ROOT

    configure_git_identity()
    authed_url = _with_token(repo_url, get_github_token())
    # Exit code 2 is "no such branch". Anything else (the branch is there, or the remote can't be reached) goes
    # to the clone, which fails as it always did.
    if create_from and create_from != base and _run(
            ["git", "ls-remote", "--exit-code", "--heads", authed_url, f"refs/heads/{base}"], check=False).returncode == 2:
        base_created = _clone_creating(authed_url, base, create_from)
    else:
        _run(["git", "clone", "--branch", base, "--single-branch", authed_url, str(WORKSPACE_ROOT)])

    resumed = False
    if resume_branch:
        fetched = _run(["git", "fetch", authed_url, f"+refs/heads/{resume_branch}:refs/remotes/origin/{resume_branch}"],
                       cwd=WORKSPACE_ROOT, check=False)
        if fetched.returncode == 0:
            _run(["git", "checkout", "-b", resume_branch, f"origin/{resume_branch}"], cwd=WORKSPACE_ROOT)
            resumed = True
    if not resumed:
        branch_name = branch or f"cloudagent/{_slugify(task)}-{int(time.time())}"
        _run(["git", "checkout", "-b", branch_name], cwd=WORKSPACE_ROOT)
    if not keep_credentials:
        _run(["git", "remote", "set-url", "origin", repo_url], cwd=WORKSPACE_ROOT)
    return WORKSPACE_ROOT


def related_root() -> Path:
    return WORKSPACE_ROOT.parent / RELATED_DIR


def clone_related(repos: list | None, branch: str | None = None) -> list[dict]:
    """Clone a project's related repositories next to the checkout so the agent can
    read the code its change has to fit (the API a client calls, a shared schema).

    By default they are context only: a shallow copy of the default branch, with the
    files made read-only and no token in the remote, and nothing in them is pushed.
    A repo the project marked `writable` is put on `branch` (the same name as the
    main working branch, resumed if an earlier run pushed it) so the agent can commit
    there; the harness pushes it and opens a linked pull request (push_related).

    Returns one entry per repo: {name, url, note, path, ok, error, writable, base}.
    A repo that can't be cloned is reported, not fatal."""
    out, token = [], get_github_token()
    writable_related.clear()
    root = related_root()
    for repo in (repos or [])[:MAX_RELATED]:
        url = str((repo or {}).get("url") or "").strip().rstrip("/")
        if not url:
            continue
        try:
            owner, name = owner_repo(url)
        except ValueError:
            continue
        name = re.sub(r"[^A-Za-z0-9._-]", "-", name.rsplit("/", 1)[-1])
        if any(r["name"] == name for r in out):
            name = f"{re.sub(r'[^A-Za-z0-9._-]', '-', owner)}-{name}"
        target = root / name
        writable = bool(repo.get("writable")) and bool(branch)
        entry = {"name": name, "url": url, "note": str(repo.get("note") or "").strip()[:300],
                 "path": f"../{RELATED_DIR}/{name}", "ok": True, "error": "", "writable": writable, "base": ""}
        if not (target / ".git").exists():
            root.mkdir(parents=True, exist_ok=True)
            done = _run(["git", "clone", "--depth", "1", "--quiet", _with_token(url, token), str(target)], check=False)
            if done.returncode != 0:
                message = (done.stderr or done.stdout).strip()[-300:]
                entry.update(ok=False, error=message.replace(token, "***") if token else message)
                out.append(entry)
                continue
            _run(["git", "remote", "set-url", "origin", url], cwd=target, check=False)
            if writable:
                entry["base"] = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=target, check=False).stdout.strip()
                fetched = _run(["git", "fetch", "--depth", "50", _with_token(url, token),
                                f"+refs/heads/{branch}:refs/remotes/origin/{branch}"], cwd=target, check=False)
                start = [f"origin/{branch}"] if fetched.returncode == 0 else []     # an earlier run's linked branch
                _run(["git", "checkout", "-B", branch, *start], cwd=target, check=False)
            else:
                _run(["chmod", "-R", "a-w", str(target)], check=False)
        elif writable:
            entry["base"] = _run(["git", "rev-parse", "--abbrev-ref", "origin/HEAD"], cwd=target, check=False).stdout.strip().removeprefix("origin/")
        if writable:
            writable_related.add(name)
        out.append(entry)
    return out


def related_state(entry: dict) -> dict:
    """What the agent did in a writable related repo: commits beyond its default
    branch, and anything left uncommitted."""
    target = related_root() / entry["name"]
    base = entry.get("base") or "main"
    return {"commits": _run(["git", "log", "--oneline", f"origin/{base}..HEAD"], cwd=target, check=False).stdout.strip().splitlines(),
            "dirty": _run(["git", "status", "--porcelain"], cwd=target, check=False).stdout.strip(),
            "diff": _run(["git", "diff", f"origin/{base}", "HEAD"], cwd=target, check=False).stdout}


def push_related(entry: dict, branch: str) -> None:
    """Push a writable related repo's branch, the way push() does for the main checkout."""
    token = get_github_token()
    result = _run(["git", "push", _with_token(entry["url"], token), f"HEAD:refs/heads/{branch}"],
                  cwd=related_root() / entry["name"], check=False)
    if result.returncode != 0:
        message = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"git push to {entry['name']} failed: " + (message.replace(token, "***") if token else message))


def related_overview(related: list[dict], max_chars: int = 6000) -> str:
    """What the agent is told about the related repos: where they are, what each is,
    and enough of a map (top level + start of the README) to know where to look."""
    parts = []
    for repo in related:
        if not repo.get("ok"):
            continue
        target = related_root() / repo["name"]
        top = sorted((e.name + ("/" if e.is_dir() else "") for e in target.iterdir() if e.name != ".git"),
                     key=lambda n: (not n.endswith("/"), n.lower()))[:40]
        readme = next((f for f in sorted(target.iterdir()) if f.is_file() and f.name.lower().startswith("readme")), None)
        intro = " ".join(readme.read_text(errors="replace")[:1500].split())[:600] if readme else ""
        parts.append(f"### {repo['name']} (`{repo['path']}/`){' - YOU MAY CHANGE THIS ONE' if repo.get('writable') else ''}\n"
                     + (f"{repo['note']}\n" if repo["note"] else "")
                     + f"Top level: {', '.join(top) or '(empty)'}\n"
                     + (f"README begins: {intro}\n" if intro else ""))
    if not parts:
        return ""
    changeable = [r["name"] for r in related if r.get("ok") and r.get("writable")]
    rules = ("You cannot change them and nothing in them is published; if the issue needs a change over there, do your "
             "side here and say what is needed there in your summary.")
    if changeable:
        rules = (f"You may change {', '.join(changeable)} when the issue needs a change there: edit the files (edit_file and write_file "
                 "take the paths below), then commit inside that repository (`cd <path> && git add -A && git commit -m ...`). "
                 "The factory opens a pull request there, linked to this one. Its own tests are not part of this project's "
                 "checks, so run them yourself if it has any. Change it only for what this issue needs, and always make "
                 "this repository's side of the change too. The others are read-only.")
    return ("## Related repositories\n"
            "This project has other repositories, checked out beside this one. Read them when your change "
            "has to match something that lives there (an API you call or serve, a shared type, a config format): use "
            "read_file and list_dir with the paths below, or the shell. " + rules + "\n\n" + "\n".join(parts))[:max_chars]


def push(repo_url: str, branch: str) -> None:
    """Push the working branch using the token directly, for checkouts whose
    remote doesn't carry it. Raises with git's message if the push is refused."""
    token = get_github_token()
    result = _run(["git", "push", _with_token(repo_url, token), f"HEAD:refs/heads/{branch}"], cwd=WORKSPACE_ROOT, check=False)
    if result.returncode != 0:
        message = (result.stderr or result.stdout).strip()
        raise RuntimeError("git push failed: " + (message.replace(token, "***") if token else message))


def git(*args: str) -> str:
    """Output of a git command in the checkout ('' if it fails)."""
    return _run(["git", *args], cwd=WORKSPACE_ROOT, check=False).stdout.strip()


MAX_SNAPSHOT_BYTES = 20_000_000


def snapshot() -> str:
    """Everything that differs from where the branch forked - commits, uncommitted edits and
    new files alike - as one patch `restore` can apply to a fresh clone. '' when there is
    nothing, or it can't be made. Works on a copy of the index, so it is safe to take while
    the agent is using git."""
    fork = git("merge-base", f"origin/{base_branch}", "HEAD")
    if not fork:
        return ""
    index = WORKSPACE_ROOT.parent / ".snapshot-index"
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}
    try:
        shutil.copyfile(WORKSPACE_ROOT / ".git" / "index", index)
        subprocess.run(["git", "add", "-A"], cwd=WORKSPACE_ROOT, env=env, check=True, capture_output=True, timeout=300)
        patch = subprocess.run(["git", "diff", "--cached", "--binary", fork], cwd=WORKSPACE_ROOT, env=env, check=True,
                               capture_output=True, text=True, errors="replace", timeout=300).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[workspace] couldn't snapshot the work in hand: {exc}")
        return ""
    finally:
        index.unlink(missing_ok=True)
    return patch if patch.strip() and len(patch) <= MAX_SNAPSHOT_BYTES else ""


def _worktree_tree(repo: Path) -> str:
    """The tree `git add -A` would commit in `repo`: the tracked files as they are in the working copy, plus
    the untracked files git doesn't ignore. Staged into a copy of the index, as `snapshot` does."""
    with tempfile.TemporaryDirectory(prefix="fingerprint-") as scratch:
        index = Path(scratch) / "index"
        env = {**os.environ, "GIT_INDEX_FILE": str(index)}
        if (repo / ".git" / "index").exists():
            # With the index's own modification time. Git only trusts a file's size and time over its contents when
            # the file is older than the index; a copy stamped "now" would hide a same-size edit made right after
            # the agent's last `git add`.
            shutil.copy2(repo / ".git" / "index", index)
        subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True, capture_output=True, timeout=300)
        return subprocess.run(["git", "write-tree"], cwd=repo, env=env, check=True, capture_output=True, text=True,
                              timeout=300).stdout.strip()


def _tracked_paths(repo: Path) -> str:
    """Names which paths git tracks in `repo` (the agent's own index, read and not written). A check that lists
    its files with git (`git ls-files | xargs ...`, `pre-commit run --all-files`) never looks at a file that
    isn't tracked yet, so the same contents are not the same thing to it before and after the file's `git add`."""
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=repo, check=True, capture_output=True, timeout=300).stdout
    return hashlib.sha256(listed).hexdigest()


def fingerprint() -> str | None:
    """Names the contents of every file that would go into the pull request, committed or not, and which of
    them git tracks: in the checkout and in every related repository cloned beside it, the tracked files as they
    are in the working copy plus the untracked files git doesn't ignore. Committing what is tracked doesn't
    change it; any edit, new file or deletion does, and so does starting to track a file (or ceasing to). Files
    git ignores are left out: test runs rewrite their own caches. None when it can't be computed, which must be
    read as "different from everything". Safe to take while the agent is using git."""
    try:
        beside = related_root()
        repos = [WORKSPACE_ROOT] + sorted(d for d in (beside.iterdir() if beside.is_dir() else []) if (d / ".git").exists())
        trees = [[repo.name if repo != WORKSPACE_ROOT else "", _worktree_tree(repo), _tracked_paths(repo)] for repo in repos]
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[workspace] couldn't fingerprint the files: {exc}")
        return None
    return hashlib.sha256(json.dumps(trees).encode()).hexdigest() if all(tree for _, tree, _ in trees) else None


def restore(patch: str, message: str) -> bool:
    """Apply a `snapshot` to this checkout and commit it. False, with the checkout left as it
    was, when it no longer applies (the base branch moved under it)."""
    path = WORKSPACE_ROOT.parent / "earlier-attempt.patch"
    path.write_text(patch if patch.endswith("\n") else patch + "\n")
    for how in (["--index"], ["--index", "--3way"]):
        if _run(["git", "apply", "--binary", *how, str(path)], cwd=WORKSPACE_ROOT, check=False).returncode == 0:
            return _run(["git", "commit", "-q", "-m", message], cwd=WORKSPACE_ROOT, check=False).returncode == 0
        _run(["git", "reset", "-q", "--hard"], cwd=WORKSPACE_ROOT, check=False)
        _run(["git", "clean", "-fdq"], cwd=WORKSPACE_ROOT, check=False)
    return False


def current_branch() -> str:
    result = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=WORKSPACE_ROOT)
    return result.stdout.strip()


def branch_diff() -> dict:
    """Everything on the working branch vs. where it forked from base_branch:
    commits plus uncommitted edits to tracked files, and untracked files."""
    fork_point = _run(["git", "merge-base", f"origin/{base_branch}", "HEAD"], cwd=WORKSPACE_ROOT).stdout.strip()
    diff = _run(["git", "diff", fork_point], cwd=WORKSPACE_ROOT).stdout
    stat = _run(["git", "diff", "--stat", fork_point], cwd=WORKSPACE_ROOT).stdout
    commits = _run(["git", "log", "--oneline", f"{fork_point}..HEAD"], cwd=WORKSPACE_ROOT).stdout
    untracked = _run(["git", "ls-files", "--others", "--exclude-standard"], cwd=WORKSPACE_ROOT).stdout.split()
    truncated = len(diff) > MAX_DIFF_CHARS
    return {
        "branch": current_branch(),
        "base": base_branch,
        "commits": commits.splitlines(),
        "stat": stat,
        "diff": diff[:MAX_DIFF_CHARS],
        "truncated": truncated,
        "untracked": untracked,
    }
