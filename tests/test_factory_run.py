"""The in-sandbox pipeline end to end, against a real git repo, with a
scripted stand-in for the model."""

import asyncio
import json
import re
import subprocess
import sys
import time

import pytest

from agent import factory_run, review, workspace
from agent.tools import factory as factory_tools
from factory import board, dispatch, store, sync
from factory.trackers import github

BROKEN = "def add(a, b)\n    return a + b\n"            # missing colon: fails the compile check
WRONG = "def add(a, b):\n    return a - b\n"            # compiles, fails the test
RIGHT = "def add(a, b):\n    return a + b\n"


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class ScriptedAgent:
    """Plays the model: each turn runs the next scripted step (which edits
    and commits like the real agent would), then 'says' something."""

    usage = {"inputTokens": 1000, "outputTokens": 200}        # what each model call reports

    def __init__(self, steps):
        self.steps, self.prompts = list(steps), []

    async def stream_async(self, prompt):
        self.prompts.append(prompt)
        step = self.steps.pop(0) if self.steps else None
        reply = (step() if step else None) or "done"
        yield {"event": {"contentBlockDelta": {"delta": {"text": reply}}}}
        yield {"event": {"metadata": {"usage": dict(self.usage)}}}


class _Link:
    """What following a signed link gives: the object's bytes, as urllib's response has them. With `hold`, it
    stops after the first `first` bytes until that event is set: a transfer that is still going on."""

    def __init__(self, body: bytes, hold=None, first=1):
        import io
        import threading

        self.headers = {"Content-Length": str(len(body))}
        self._body, self._hold, self._first, self.stalled = io.BytesIO(body), hold, first, threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self, size=-1):
        if self._hold is not None:
            if self._body.tell() < self._first:
                return self._body.read(self._first)
            self.stalled.set()               # what came before this is in the file by now
            assert self._hold.wait(60)
        return self._body.read(size)


def _refused(status):
    """What urllib raises for a link S3 refuses: 403 once it has expired, 404 when the object is gone."""
    import io
    import urllib.error

    return urllib.error.HTTPError("https://artifacts.example/", status, "refused", {}, io.BytesIO())


@pytest.fixture
def sandbox(tmp_path, project, tracker, monkeypatch):
    """A remote repo with a gate (compile + test), an empty workspace, and a claimed item."""
    remote, seed, work = tmp_path / "remote.git", tmp_path / "seed", tmp_path / "workspace"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    _git(tmp_path, "init", "-q", "-b", "main", str(seed))
    (seed / "calc.py").write_text("def add(a, b):\n    return b + a\n")   # the gate passes before the agent starts
    (seed / "test_calc.py").write_text("from calc import add\nassert add(2, 3) == 5, 'add(2, 3) should be 5'\n")
    (seed / ".cloudagent").mkdir()
    (seed / ".cloudagent" / "factory.json").write_text(
        '{"checks": [{"name": "compile", "command": "%s -m py_compile calc.py"},'
        ' {"name": "test", "command": "%s test_calc.py"}]}' % (sys.executable, sys.executable))
    (seed / ".gitignore").write_text("__pycache__/\n")
    for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
                 ["push", "-q", str(remote), "main"]):
        _git(seed, *args)

    monkeypatch.setattr(workspace, "WORKSPACE_ROOT", work)
    monkeypatch.setattr(factory_run, "repo_ready", False)
    opened = []
    monkeypatch.setattr(github.GitHub, "open_pull_request",
                        lambda self, title, body, head, base, draft=False:
                        opened.append({"title": title, "body": body, "head": head, "base": base})
                        or {"number": 7, "html_url": "https://github.com/acme/demo/pull/7"})

    async def approve(*_args):
        return {"verdict": "approve", "summary": "looks right", "findings": []}, {"input_tokens": 50, "output_tokens": 5}

    monkeypatch.setattr(review, "review", approve)
    store.update_project("demo", repo_url=str(remote))
    tracker.add(1, "add() returns the wrong result", "It should return the sum.")

    class Sandbox:
        pass

    box = Sandbox()
    box.remote, box.work, box.opened, box.tracker = remote, work, opened, tracker

    # The sandbox can't read the bucket: the dispatcher signs it a link to the project's dependency cache, and
    # `depcache.Download` follows that with urllib. Follow it here to moto's bucket, with a client of the test's own.
    import urllib.request
    from urllib.parse import unquote, urlparse

    import boto3

    from factory import config
    bucket, urlopen = boto3.client("s3", region_name=config.REGION), urllib.request.urlopen
    box.fetched = []                         # the object key of every signed link that was followed
    box.serve = lambda key: bucket.get_object(Bucket=config.BUCKET_NAME, Key=key)["Body"].read()     # or a _Link, or it raises

    def follow(url, *args, **kwargs):
        if "X-Amz-Signature" not in str(url):
            return urlopen(url, *args, **kwargs)
        key = unquote(urlparse(url).path).lstrip("/")
        box.fetched.append(key)
        try:
            body = box.serve(key)
        except bucket.exceptions.NoSuchKey:
            raise _refused(404) from None
        return body if isinstance(body, _Link) else _Link(body)

    monkeypatch.setattr(urllib.request, "urlopen", follow)

    def write(text, message="fix add"):
        (work / "calc.py").write_text(text)
        _git(work, "commit", "-qam", message)

    def start(steps, item_id="1", **item_fields):
        store.upsert_item("demo", item_id, {"title": tracker.issues[item_id].title, "body": tracker.issues[item_id].body,
                                             "url": "https://t/1", **item_fields})
        claimed = store.claim_item("demo", item_id, "session-1")
        slot = store.acquire_slot("demo", 2, "session-1")
        box.agent = ScriptedAgent(steps) if steps is not None else None
        if box.agent:           # with no steps the run builds its own agents, the real agent library: see `bedrock`
            monkeypatch.setattr(factory_run, "build_agent", lambda *a, **k: box.agent)
        payload = {"project": store.get_project("demo"), "item": claimed, "resume": dispatch.resume_links(store.get_project("demo"), claimed),
                   "deps_cache": dispatch.deps_link(store.get_project("demo"), claimed),
                   "lock": {"owner": "session-1", "fence": claimed["fence"], "slot": slot}}
        asyncio.run(factory_run.run(payload))
        return store.get_item("demo", item_id)

    box.write, box.start = write, start
    box.branches = lambda: _git(remote, "branch", "--format=%(refname:short)").split()
    return box


def test_failures_go_back_to_the_agent_until_the_gate_passes_then_a_pr_opens(sandbox):
    item = sandbox.start([
        lambda: sandbox.write(BROKEN),                  # turn 1: doesn't even compile
        lambda: sandbox.write(WRONG),                   # turn 2: compiles, test fails
        lambda: sandbox.write(RIGHT),                   # turn 3: correct
        lambda: "Fixed add() to return the sum.",       # turn 4: the PR description
    ])
    task, fix1, fix2, _describe = sandbox.agent.prompts

    # The first prompt carries the issue, the gate, and the code context.
    assert "add() returns the wrong result" in task and "calc.py" in task and "py_compile" in task
    # Each failure came straight back with the tool's own stderr.
    assert "fix round 1 of 5" in fix1 and "## compile failed (exit code 1)" in fix1 and "SyntaxError" in fix1
    assert "fix round 2 of 5" in fix2 and "## test failed" in fix2 and "add(2, 3) should be 5" in fix2
    assert "compile failed" not in fix2

    # Only then did anything leave the sandbox.
    assert item["status"] == store.IN_REVIEW and item["pr_number"] == 7 and "lock_owner" not in item
    # Four turns of the agent, and three reviews: one beside each gate run, counted toward the run's review rounds or not.
    assert item["tokens"]["input_tokens"] == 4150
    branch = item["branch"]
    assert branch.startswith("factory/1-add-returns-the-wrong-result") and sandbox.branches() == [branch, "main"]
    assert _git(sandbox.remote, "show", f"{branch}:calc.py") == RIGHT
    pr = sandbox.opened[0]
    assert pr["head"] == branch and pr["base"] == "main" and pr["title"] == "add() returns the wrong result (#1)"
    assert "Fixed add() to return the sum." in pr["body"] and "Resolves #1" in pr["body"]
    assert "needed 2 fix round(s)" in pr["body"] and "| passed |" in pr["body"] and "approve - looks right" in pr["body"]
    assert store.item_for_pr("demo", 7)["item_id"] == "1"

    # The token never sits in the checkout's remote, so the agent's own shell can't push.
    assert _git(sandbox.work, "remote", "get-url", "origin") == str(sandbox.remote) + "\n"
    assert board.IN_REVIEW in sandbox.tracker.issues["1"].labels
    assert any("opened a pull request" in text for _, text in sandbox.tracker.comments)
    assert store.busy_slots("demo") == 0 and store.finished_sessions() == ["session-1"]
    kinds = [e["kind"] for e in store.list_events("demo", "1")]
    assert kinds.count("checks") == 3 and "review" in kinds and "published" in kinds


# ---- an item that targets another branch than the project's base branch (issue 240) ----

def _try_x(sandbox, tmp_path, monkeypatch):
    """Push a `try-x` branch to the remote whose tip has a commit `main` lacks: a file of its own.
    Returns a clone of the remote, on that branch."""
    other = tmp_path / "try-x"
    _git(tmp_path, "clone", "-q", str(sandbox.remote), str(other))
    _git(other, "checkout", "-q", "-b", "try-x")
    (other / "extra.py").write_text("EXTRA = 1\n")
    _git(other, "add", "-A")
    _git(other, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "only on try-x")
    _git(other, "push", "-q", "origin", "try-x")
    monkeypatch.setattr(workspace, "base_branch", workspace.base_branch)     # the run sets it: put back for the tests that follow
    return other


def test_an_item_with_a_target_branch_is_cloned_from_it_and_its_pull_request_opens_against_it(sandbox, tmp_path, monkeypatch):
    _try_x(sandbox, tmp_path, monkeypatch)
    kept, reviewed, seen = {}, [], {}
    monkeypatch.setattr(factory_run.Run, "upload_artifacts", lambda self: kept.update(self.artifacts))

    async def approve(*args):
        reviewed.append(args[-1])                    # the diff the reviewer reads: from the gate's fork point
        return {"verdict": "approve", "summary": "looks right", "findings": []}, {"input_tokens": 50, "output_tokens": 5}

    monkeypatch.setattr(review, "review", approve)

    def fix():
        seen["extra"] = (sandbox.work / "extra.py").read_text()        # the checkout is try-x's, not main's
        seen["base"] = workspace.branch_diff()["base"]                  # what the agent's own diff tool compares with
        sandbox.write(RIGHT)

    item = sandbox.start([fix, lambda: "Fixed add() to return the sum."], target_branch="try-x")
    assert seen == {"extra": "EXTRA = 1\n", "base": "try-x"}
    assert item["status"] == store.IN_REVIEW and item["pr_number"] == 7
    branch = item["branch"]
    assert sandbox.opened[0]["base"] == "try-x" and sandbox.opened[0]["head"] == branch
    assert sandbox.branches() == [branch, "main", "try-x"]
    assert _git(sandbox.remote, "log", "--format=%s", f"try-x..{branch}") == "fix add\n"       # one commit on top of try-x
    assert _git(sandbox.remote, "log", "--format=%s", f"main..{branch}") == "fix add\nonly on try-x\n"

    # The saved patch and the reviewer's diff hold the agent's change, not what try-x has that main lacks.
    assert "+    return a + b" in kept["diff.patch"] and "extra.py" not in kept["diff.patch"]
    assert reviewed and all("calc.py" in diff and "extra.py" not in diff for diff in reviewed)
    assert "origin/main" not in "\n".join(sandbox.agent.prompts)
    assert [e["message"] for e in store.list_events("demo", "1") if e["kind"] == "baseline"][-1].endswith("already failing: none")


def test_the_review_gate_and_a_rework_of_an_item_with_a_target_branch_use_that_branch(sandbox, tmp_path, monkeypatch):
    import shutil

    _try_x(sandbox, tmp_path, monkeypatch)
    store.update_project("demo", approve_before_pr=True)
    item = sandbox.start([lambda: sandbox.write(RIGHT), lambda: "Fixed add() to return the sum."], target_branch="try-x")
    assert item["status"] == store.IN_REVIEW and sandbox.opened == [] and item["branch"] in sandbox.branches()
    assert item["pending_pr"]["base"] == "try-x"

    # Sent back, in a fresh sandbox: the rework clones the target too, and is told to compare with it.
    shutil.rmtree(sandbox.work)
    monkeypatch.setattr(factory_run, "repo_ready", False)
    assert sync.rework(store.get_project("demo"), item, "desktop app", "Name the arguments x and y.")
    seen = {}

    def rename():
        seen["extra"] = (sandbox.work / "extra.py").exists()
        seen["ahead"] = _git(sandbox.work, "log", "--format=%s", "origin/try-x..HEAD")
        sandbox.write("def add(x, y):\n    return x + y\n", "rename")

    again = sandbox.start([rename, lambda: "Renamed."], target_branch="try-x")
    task = sandbox.agent.prompts[0]
    assert seen == {"extra": True, "ahead": "fix add\n"}
    assert "This is a rework" in task and "the diff against origin/try-x first" in task and "origin/main" not in task
    assert again["status"] == store.IN_REVIEW and again["branch"] == item["branch"] and again["pending_pr"]["base"] == "try-x"
    assert _git(sandbox.remote, "log", "--format=%s", f"try-x..{item['branch']}") == "rename\nfix add\n"


@pytest.mark.parametrize("applies", [True, False])
def test_a_retry_of_an_item_with_a_target_branch_is_told_about_that_branch(sandbox, tmp_path, monkeypatch, applies):
    import shutil

    import boto3

    from urllib.parse import unquote, urlparse

    from factory import config
    other = _try_x(sandbox, tmp_path, monkeypatch)
    s3 = boto3.client("s3", region_name=config.REGION)
    s3.create_bucket(Bucket="artifacts", CreateBucketConfiguration={"LocationConstraint": config.REGION})
    monkeypatch.setattr(config, "BUCKET_NAME", "artifacts")

    def download(url):                 # the signed links the dispatcher gives the sandbox to an earlier attempt's work
        path = unquote(urlparse(url).path)
        return s3.get_object(Bucket="artifacts", Key=path[path.index("runs/"):])["Body"].read().decode()

    monkeypatch.setattr(factory_run, "_download", download)
    store.update_project("demo", max_fix_iterations=1)
    failed = sandbox.start([lambda: sandbox.write(WRONG, "start on add"), lambda: "can't see it"], target_branch="try-x")
    assert failed["status"] == store.FAILED and failed["resume_attempt"] == 1
    saved = s3.get_object(Bucket="artifacts", Key="runs/demo/1/attempt-1/resume.patch")["Body"].read().decode()
    assert "calc.py" in saved and "extra.py" not in saved            # the work in hand, from where it left try-x

    if not applies:                    # try-x moves under the kept work: the same lines, changed another way
        (other / "calc.py").write_text("def add(a, b):\n    # the sum\n    return sum([b, a])\n")
        _git(other, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "another add")
        _git(other, "push", "-q", "origin", "try-x")
    shutil.rmtree(sandbox.work)        # a fresh sandbox
    monkeypatch.setattr(factory_run, "repo_ready", False)
    assert sync.requeue(store.get_project("demo"), "1", "retry")
    item = sandbox.start([lambda: sandbox.write(RIGHT), lambda: "Fixed add()."], target_branch="try-x")
    task = sandbox.agent.prompts[0]
    [resumed] = [e["message"] for e in store.list_events("demo", "1") if e["kind"] == "resumed"]
    assert "You are continuing this issue, not starting it" in task
    assert "origin/main" not in task and "the base branch" not in task
    if applies:
        assert "the diff against origin/try-x before anything else" in task
        assert "Dependencies were installed for origin/try-x: if that work added any, install them." in task
        assert "Every check listed passed on origin/try-x, before any change and before the carried-over work was applied." in task
        assert resumed == "continuing from the work an earlier attempt left"
    else:
        assert "Its changes no longer apply to origin/try-x, so the checkout is clean" in task
        assert resumed == "an earlier attempt's work no longer applies to origin/try-x; it is given to the agent to read"
    assert item["status"] == store.IN_REVIEW and sandbox.opened[0]["base"] == "try-x"


@pytest.mark.parametrize("name", ["-x", "try..x", "try x", "--upload-pack=touch x"])
def test_an_item_whose_target_branch_is_not_a_branch_name_fails_before_git_is_run(sandbox, monkeypatch, name):
    ran, real = [], subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda cmd, *args, **kwargs: ran.append(cmd) or real(cmd, *args, **kwargs))
    item = sandbox.start([lambda: sandbox.write(RIGHT)], target_branch=name)
    monkeypatch.setattr(subprocess, "run", real)

    assert item["status"] == store.FAILED and "lock_owner" not in item
    assert "target branch" in item["error"] and repr(name) in item["error"]
    assert repr(name) in sandbox.tracker.comments[-1][1] and board.FAILED in sandbox.tracker.issues["1"].labels
    # No retry in a fresh sandbox would do better, and nothing was cloned: git never saw the name.
    assert not any("git" in str(cmd) for cmd in ran) and not sandbox.work.exists() and sandbox.agent.prompts == []
    assert sandbox.branches() == ["main"] and sandbox.opened == []
    assert store.busy_slots("demo") == 0 and store.finished_sessions() == ["session-1"]


def test_an_item_without_a_target_branch_uses_the_projects_base_branch(sandbox, tmp_path, monkeypatch):
    _try_x(sandbox, tmp_path, monkeypatch)
    store.update_project("demo", base_branch="try-x")
    item = sandbox.start([lambda: sandbox.write(RIGHT), lambda: "Fixed add()."])
    assert item["status"] == store.IN_REVIEW and sandbox.opened[0]["base"] == "try-x" and (sandbox.work / "extra.py").exists()

    # And an item's own target wins over it.
    store.update_project("demo", base_branch="develop")
    assert factory_run.Run({"project": store.get_project("demo"), "item": {"item_id": "2", "target_branch": "try-x"},
                            "lock": {"owner": "s", "fence": 1}}).target == "try-x"
    assert factory_run.Run({"project": store.get_project("demo"), "item": {"item_id": "2", "target_branch": None},
                            "lock": {"owner": "s", "fence": 1}}).target == "develop"


# ---- a target branch the remote doesn't have yet is created from the project's base branch (issue 241) ----

def _git_calls(monkeypatch):
    """Every git command `workspace` runs from here on, as a list that fills while the run goes."""
    ran, real = [], workspace._run
    monkeypatch.setattr(workspace, "_run", lambda cmd, *args, **kwargs: ran.append(cmd) or real(cmd, *args, **kwargs))
    for name in ("base_branch", "base_created"):          # the run sets them: put back for the tests that follow
        monkeypatch.setattr(workspace, name, getattr(workspace, name))
    return ran


def _created(item_id="1"):
    return [e["message"] for e in store.list_events("demo", item_id) if "created branch" in e["message"]]


def test_a_target_branch_the_remote_lacks_is_created_from_the_base_branch_and_the_history_says_so(sandbox, monkeypatch):
    ran, kept, seen = _git_calls(monkeypatch), {}, {}
    monkeypatch.setattr(factory_run.Run, "upload_artifacts", lambda self: kept.update(self.artifacts))
    main = _git(sandbox.remote, "rev-parse", "main")

    def fix():
        # The checkout is what a clone of try-x would be: on a branch forked from origin/try-x, which can be fetched.
        seen["refs"] = _git(sandbox.work, "for-each-ref", "--format=%(refname:short)", "refs/heads", "refs/remotes").split()
        seen["fetch"] = _git(sandbox.work, "config", "--get-all", "remote.origin.fetch").split()
        seen["fork"] = _git(sandbox.work, "merge-base", "origin/try-x", "HEAD")
        _git(sandbox.work, "fetch", "-q", "origin")
        seen["base"] = workspace.branch_diff()["base"]
        sandbox.write(RIGHT)

    item = sandbox.start([fix, lambda: "Fixed add() to return the sum."], target_branch="try-x")
    assert item["status"] == store.IN_REVIEW and item["pr_number"] == 7
    branch = item["branch"]
    assert seen == {"refs": [branch, "try-x", "origin", "origin/try-x"], "fetch": ["+refs/heads/try-x:refs/remotes/origin/try-x"],
                    "fork": main, "base": "try-x"}
    assert sandbox.branches() == [branch, "main", "try-x"]
    assert sandbox.opened[0]["base"] == "try-x" and sandbox.opened[0]["head"] == branch

    # The new branch is where main was when the run started, main is where it was, and the agent's commit is on its own branch.
    assert _git(sandbox.remote, "rev-parse", "try-x") == _git(sandbox.remote, "rev-parse", "main") == main
    assert _git(sandbox.remote, "log", "--format=%s", f"try-x..{branch}") == "fix add\n"
    assert "+    return a + b" in kept["diff.patch"]

    assert _created() == ["created branch `try-x` from `main`: it did not exist"]
    assert workspace.base_created is True
    assert [cmd[1:4] for cmd in ran if cmd[1] in ("ls-remote", "clone")] == [
        ["ls-remote", "--exit-code", "--heads"], ["clone", "--branch", "main"]]


def test_a_target_branch_the_remote_has_is_cloned_as_before_and_nothing_is_pushed_to_it(sandbox, tmp_path, monkeypatch):
    _try_x(sandbox, tmp_path, monkeypatch)
    ran, tip = _git_calls(monkeypatch), _git(sandbox.remote, "rev-parse", "try-x")
    item = sandbox.start([lambda: sandbox.write(RIGHT), lambda: "Fixed add()."], target_branch="try-x")

    assert item["status"] == store.IN_REVIEW and sandbox.opened[0]["base"] == "try-x"
    assert _git(sandbox.remote, "rev-parse", "try-x") == tip and _created() == [] and workspace.base_created is False
    assert ["git", "clone", "--branch", "try-x", "--single-branch", str(sandbox.remote), str(sandbox.work)] in ran
    # Asked once whether it exists; the one push is the working branch's.
    assert len([cmd for cmd in ran if cmd[:2] == ["git", "ls-remote"]]) == 1
    assert [cmd[-1] for cmd in ran if cmd[:2] == ["git", "push"]] == [f"HEAD:refs/heads/{item['branch']}"]


def test_a_run_without_a_target_branch_never_asks_the_remote_whether_its_branch_exists(sandbox, monkeypatch):
    ran = _git_calls(monkeypatch)
    item = sandbox.start([lambda: sandbox.write(RIGHT), lambda: "Fixed add()."])
    assert item["status"] == store.IN_REVIEW and sandbox.opened[0]["base"] == "main"
    assert ran and not any("ls-remote" in cmd for cmd in ran) and _created() == [] and workspace.base_created is False
    assert [cmd[-1] for cmd in ran if cmd[:2] == ["git", "push"]] == [f"HEAD:refs/heads/{item['branch']}"]

    # A target that names the project's own base branch is no other branch: nothing to look up either.
    del ran[:]
    monkeypatch.setattr(workspace, "WORKSPACE_ROOT", sandbox.work.parent / "direct")
    workspace.ensure_repo(str(sandbox.remote), "main", "a task", create_from="main")
    assert ran and not any("ls-remote" in cmd for cmd in ran) and workspace.base_created is False


def test_a_target_branch_that_another_sandbox_creates_first_is_started_from_as_the_remote_has_it(sandbox, tmp_path, monkeypatch):
    ran, real, seen = _git_calls(monkeypatch), workspace._run, {}

    def race(cmd, *args, **kwargs):
        # Between this sandbox's look and its push, another one creates try-x, and its branch has moved on already.
        if cmd[:2] == ["git", "push"] and cmd[-1] == "HEAD:refs/heads/try-x" and "theirs" not in seen:
            _try_x(sandbox, tmp_path, monkeypatch)
            seen["theirs"] = _git(sandbox.remote, "rev-parse", "try-x")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(workspace, "_run", race)
    main = _git(sandbox.remote, "rev-parse", "main")

    def fix():
        seen["extra"] = (sandbox.work / "extra.py").exists()
        seen["fork"] = _git(sandbox.work, "merge-base", "origin/try-x", "HEAD")
        sandbox.write(RIGHT)

    item = sandbox.start([fix, lambda: "Fixed add()."], target_branch="try-x")
    assert item["status"] == store.IN_REVIEW and sandbox.opened[0]["base"] == "try-x"
    assert seen["theirs"] != main and seen == {"theirs": seen["theirs"], "extra": True, "fork": seen["theirs"]}
    # Their branch is untouched, and the history doesn't claim a branch this run did not create.
    assert _git(sandbox.remote, "rev-parse", "try-x") == seen["theirs"] and _git(sandbox.remote, "rev-parse", "main") == main
    assert _git(sandbox.remote, "log", "--format=%s", f"try-x..{item['branch']}") == "fix add\n"
    assert _created() == [] and workspace.base_created is False
    assert len([cmd for cmd in ran if cmd[:2] == ["git", "push"] and cmd[-1] == "HEAD:refs/heads/try-x"]) == 1


def test_a_target_branch_that_cannot_be_created_fails_the_clone_and_leaves_no_checkout(sandbox, monkeypatch):
    _git_calls(monkeypatch)
    real = workspace._run

    def refuse(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "push"]:
            return subprocess.CompletedProcess(cmd, 1, "", "remote: Permission to acme/demo.git denied")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(workspace, "_run", refuse)
    with pytest.raises(RuntimeError, match="couldn't create branch try-x from main: remote: Permission to acme/demo.git denied"):
        workspace.ensure_repo(str(sandbox.remote), "try-x", "a task", create_from="main")
    assert not (sandbox.work / ".git").exists() and sandbox.branches() == ["main"] and workspace.base_created is False


def test_nothing_is_pushed_when_the_checks_never_pass(sandbox):
    store.update_project("demo", max_fix_iterations=2)
    item = sandbox.start([lambda: sandbox.write(WRONG)] + [lambda: "I think it's fine"] * 5)
    assert item["status"] == store.FAILED and "still failing after 2 fix rounds: test" in item["error"]
    assert sandbox.branches() == ["main"] and sandbox.opened == []
    assert len(sandbox.agent.prompts) == 3                         # the task + exactly 2 fix rounds
    issue, comment = sandbox.tracker.comments[-1]
    assert "Nothing was pushed" in comment and "add(2, 3) should be 5" in comment
    assert board.FAILED in sandbox.tracker.issues["1"].labels and "lock_owner" not in item


def test_an_agent_that_loses_its_lock_publishes_nothing(sandbox):
    def stolen():
        sandbox.write(RIGHT)
        # The lease runs out mid-task (e.g. the sandbox stalled) and another agent takes the item.
        held = store.get_item("demo", "1")
        store.table().update_item(Key={"pk": "ITEMS#demo", "sk": "1"}, UpdateExpression="SET lock_expires = :t",
                                  ExpressionAttributeValues={":t": 1})
        assert store.expire_lock({**held, "lock_expires": 1}, store.READY, "stalled")
        assert store.claim_item("demo", "1", "session-2")

    item = sandbox.start([stolen])
    assert sandbox.branches() == ["main"] and sandbox.opened == []
    assert item["lock_owner"] == "session-2" and item["status"] == store.CLAIMED and item["fence"] == 2


def test_uncommitted_work_and_review_findings_are_also_sent_back(sandbox, monkeypatch):
    verdicts = [
        {"verdict": "request_changes", "summary": "misses negatives",
         "findings": [{"severity": "blocking", "file": "calc.py", "line": 2, "comment": "add a test for negative numbers"}]},
        {"verdict": "approve", "summary": "good", "findings": []},
    ]

    async def reviewer(*_args):
        return verdicts.pop(0), {}

    monkeypatch.setattr(review, "review", reviewer)

    def forgot_to_commit():
        (sandbox.work / "calc.py").write_text(RIGHT)

    item = sandbox.start([
        forgot_to_commit,
        lambda: _git(sandbox.work, "commit", "-qam", "fix add"),
        lambda: sandbox.write(RIGHT + "# negatives covered\n", "cover negatives"),
        lambda: "Description.",
    ])
    _task, commit_prompt, review_prompt, _ = sandbox.agent.prompts
    assert "## uncommitted changes" in commit_prompt and "calc.py" in commit_prompt
    assert "[blocking] calc.py:2: add a test for negative numbers" in review_prompt
    assert item["status"] == store.IN_REVIEW and verdicts == []


def test_a_prd_is_planned_into_dependent_sub_issues(sandbox):
    sandbox.tracker.add(9, "PRD: subtraction support", "Users need subtract() and docs.", labels=["factory", "prd"])
    plan = [
        {"key": "impl", "title": "Add subtract()", "description": "In calc.py.", "acceptance_criteria": ["subtract(5, 3) == 2"]},
        {"key": "docs", "title": "Document subtract()", "description": "README.", "acceptance_criteria": ["README mentions it"],
         "depends_on": ["impl"]},
    ]

    def submit():
        factory_tools.submitted_plan = plan
        return "Two tasks."

    item = sandbox.start([submit], item_id="9", kind="prd")
    assert item["status"] == store.PLANNED and item["plan"] == plan and "lock_owner" not in item
    created = item["plan_issues"]
    docs = sandbox.tracker.issues[created["docs"]]
    assert docs.title == "Document subtract()" and docs.body.endswith("Part of #9") and docs.labels == [board.PROPOSED]
    # The dependency is a link in the tracker and no line of the description, set before the label that leads to the agents.
    assert 'depends on' not in docs.body.lower()
    assert sandbox.tracker.links == {created["docs"]: [created["impl"]]}
    assert [entry for entry in sandbox.tracker.log if entry[1] == created["docs"]] == [
        ("create", created["docs"]), ("link", created["docs"], created["impl"]), ("label", created["docs"], board.PROPOSED)]
    assert "plan_unlinked" not in item
    assert "calc.py" in sandbox.agent.prompts[0]                    # the planner saw the repo's code context
    assert "/factory approve" in sandbox.tracker.comments[-1][1] and sandbox.branches() == ["main"]
    assert "Not handed over" not in sandbox.tracker.comments[-1][1]


@pytest.mark.parametrize("auto", [False, True])
def test_the_sub_tasks_of_a_prd_with_a_target_label_are_filed_with_the_same_label(sandbox, auto):
    store.update_project("demo", auto_approve_plans=auto)
    hand_over = "factory" if auto else board.PROPOSED
    labels = ["factory", "prd", "base:try-x"]
    sandbox.tracker.add(9, "PRD: subtraction support", "Users need subtract() and docs.", labels=labels)

    def submit():
        factory_tools.submitted_plan = SUBTRACTION[:2]
        return "Two tasks."

    # The label on the issue decides, not a branch stored on the item: the sub-tasks get the label the PRD has.
    item = sandbox.start([submit], item_id="9", kind="prd", labels=labels, target_branch="another")
    assert item["status"] == store.PLANNED
    impl, docs = (sandbox.tracker.issues[item["plan_issues"][key]] for key in ("impl", "docs"))
    assert sorted(impl.labels) == sorted(docs.labels) == sorted(["base:try-x", hand_over])
    # The target label is on the one that waits from the moment it exists; the label that hands it over still follows its link.
    assert [entry for entry in sandbox.tracker.log if entry[1] == docs.id] == [
        ("create", docs.id), ("link", docs.id, impl.id), ("label", docs.id, hand_over)]

    if not auto:        # approving the plan adds the trigger label to what is already there
        result = sync.release_plan(store.get_project("demo"), item)
        assert result["released"] == [impl.id, docs.id] and not result["failed"]
        assert all("base:try-x" in issue.labels and "factory" in issue.labels for issue in (impl, docs))


def test_the_sub_tasks_of_a_prd_without_a_target_label_get_no_label_of_their_own(sandbox):
    sandbox.tracker.add(9, "PRD: subtraction support", "Users need subtract() and docs.", labels=["factory", "prd"])

    def submit():
        factory_tools.submitted_plan = SUBTRACTION[:2]
        return "Two tasks."

    # Neither a stored branch nor labels that name no one branch put a label on the sub-tasks.
    item = sandbox.start([submit], item_id="9", kind="prd", labels=["factory", "prd", "base:a", "base:b"], target_branch="another")
    assert [sandbox.tracker.issues[item["plan_issues"][key]].labels for key in ("impl", "docs")] == [[board.PROPOSED], [board.PROPOSED]]


SUBTRACTION = [
    {"key": "impl", "title": "Add subtract()", "description": "In calc.py.", "acceptance_criteria": ["subtract(5, 3) == 2"]},
    {"key": "docs", "title": "Document subtract()", "description": "README.", "acceptance_criteria": ["README mentions it"],
     "depends_on": ["impl"]},
    {"key": "cli", "title": "A subtract command", "description": "cli.py.", "acceptance_criteria": ["`calc sub 5 3` prints 2"],
     "depends_on": ["impl"]},
]


def test_a_sub_task_that_could_not_be_linked_is_recorded_on_the_prd_and_is_not_released(sandbox):
    sandbox.tracker.add(9, "PRD: subtraction support", "Users need subtract() and docs.", labels=["factory", "prd"])
    sandbox.tracker.link_errors["101"] = "the token may not link issues"       # #101 will be the impl task

    def submit():
        factory_tools.submitted_plan = SUBTRACTION[:2]
        return "Two tasks."

    item = sandbox.start([submit], item_id="9", kind="prd")
    assert item["status"] == store.PLANNED and item["plan_issues"] == {"impl": "101", "docs": "102"}
    assert sandbox.tracker.issues["102"].labels == [] and sandbox.tracker.links == {}     # filed, with neither label
    assert "Part of #9" in sandbox.tracker.issues["102"].body
    assert item["plan_unlinked"] == {"102": "not linked to #101 (the token may not link issues)"}

    events = store.list_events("demo", "9")
    failure, = [e for e in events if e["kind"] == "link_failed"]
    assert "#102" in failure["message"] and "#101" in failure["message"] and "the token may not link issues" in failure["message"]
    assert failure["data"] == {"sub_task": "102", "dependency": "101", "reason": "the token may not link issues"}
    assert "1 not handed over (#102)" in [e["message"] for e in events if e["kind"] == "planned"][0]
    comment = sandbox.tracker.comments[-1][1]
    assert "- #102: not linked to #101 (the token may not link issues)" in comment and "/factory approve" in comment

    result = sync.release_plan(store.get_project("demo"), item)
    assert result["released"] == ["101"] and list(result["failed"]) == ["102"]
    assert "not linked to #101 (the token may not link issues)" in result["failed"]["102"]
    assert "link it in the tracker" in result["failed"]["102"]
    assert sandbox.tracker.issues["102"].labels == [] and store.get_item("demo", "102") is None


def test_a_retry_of_a_plan_keeps_the_missing_links_an_earlier_attempt_found(sandbox, monkeypatch):
    store.update_project("demo", auto_approve_plans=True)
    sandbox.tracker.add(9, "PRD: subtraction support", "Users need subtract() and docs.", labels=["factory", "prd"])
    sandbox.tracker.link_errors["101"] = "the token may not link issues"
    create = sandbox.tracker.create_issue

    def create_issue(title, body, labels, parent_id=None):
        if title == "A subtract command":
            raise RuntimeError("the tracker is down")
        return create(title, body, labels, parent_id=parent_id)

    def submit():
        factory_tools.submitted_plan = SUBTRACTION
        return "Three tasks."

    monkeypatch.setattr(sandbox.tracker, "create_issue", create_issue)
    died = sandbox.start([submit], item_id="9", kind="prd")
    assert died["status"] == store.READY and died["plan_issues"] == {"impl": "101", "docs": "102"}       # to be tried again
    assert died["plan_unlinked"] == {"102": "not linked to #101 (the token may not link issues)"}      # saved with the issue it is about
    payload = dispatch.agent_payload(store.get_project("demo"), died | {"lock_owner": "x", "fence": 1}, 0)
    assert payload["item"]["plan_unlinked"] == died["plan_unlinked"]

    monkeypatch.setattr(sandbox.tracker, "create_issue", create)
    del sandbox.tracker.link_errors["101"]
    item = sandbox.start([], item_id="9", kind="prd")
    assert item["status"] == store.PLANNED and item["plan_issues"] == {"impl": "101", "docs": "102", "cli": "103"}
    assert list(sandbox.tracker.issues) == ["1", "9", "101", "102", "103"] and sandbox.tracker.links == {"103": ["101"]}    # no duplicates
    assert item["plan_unlinked"] == {"102": "not linked to #101 (the token may not link issues)"}      # not overwritten by the retry
    assert [sandbox.tracker.issues[i].labels for i in ("101", "102", "103")] == [["factory"], [], ["factory"]]
    assert len([e for e in store.list_events("demo", "9") if e["kind"] == "link_failed"]) == 1          # said once, by the attempt that saw it
    comment = sandbox.tracker.comments[-1][1]
    assert "Agents will pick the others up" in comment and "- #102: not linked to #101" in comment
    assert sync.release_plan(store.get_project("demo"), item)["failed"].keys() == {"102"}


def test_the_review_gate_holds_the_pull_request_until_a_person_approves(sandbox, monkeypatch):
    store.update_project("demo", approve_before_pr=True)
    item = sandbox.start([lambda: sandbox.write(RIGHT), lambda: "Fixed add() to return the sum."])

    # The work is safe on GitHub as a branch, but no pull request exists yet.
    assert item["status"] == store.IN_REVIEW and not item.get("pr_number") and "lock_owner" not in item
    assert sandbox.opened == [] and item["branch"] in sandbox.branches()
    assert item["pending_pr"]["title"] == "add() returns the wrong result (#1)" and item["pending_pr"]["base"] == "main"
    assert "Fixed add() to return the sum." in item["pending_pr"]["body"]
    assert any("waiting" in text and "review the diff" in text for _, text in sandbox.tracker.comments)
    assert "ready" in [e["kind"] for e in store.list_events("demo", "1")]

    # Asking for changes before approving sends it back to an agent on the same branch, and the gate holds again.
    assert sync.rework(store.get_project("demo"), item, "desktop app", "Name the arguments x and y.")
    again = sandbox.start([lambda: sandbox.write("def add(x, y):\n    return x + y\n", "rename"), lambda: "Renamed."])
    assert "not yet a pull request" in sandbox.agent.prompts[0] and "Name the arguments x and y." in sandbox.agent.prompts[0]
    assert "Every check listed passed on the code as you found it" in sandbox.agent.prompts[0]      # the branch, as the rework found it
    assert again["status"] == store.IN_REVIEW and not again.get("pr_number") and sandbox.opened == []
    assert "Renamed." in again["pending_pr"]["body"]

    # Approving opens exactly the pull request the agent prepared.
    class Host:
        def open_pull_request(self, title, body, head, base):
            sandbox.opened.append({"title": title, "body": body, "head": head, "base": base})
            return {"number": 7, "html_url": "https://github.com/acme/demo/pull/7"}

    monkeypatch.setattr(sync, "code_host", lambda p: Host())
    sync.open_pending_pr(store.get_project("demo"), again, "approved in the desktop app")
    done = store.get_item("demo", "1")
    assert done["pr_number"] == 7 and "pending_pr" not in done and done["status"] == store.IN_REVIEW
    assert sandbox.opened[0]["head"] == again["branch"] and "Renamed." in sandbox.opened[0]["body"]
    assert store.item_for_pr("demo", 7)["item_id"] == "1"
    with pytest.raises(ValueError):
        sync.open_pending_pr(store.get_project("demo"), done, "again")


def test_a_conflicted_pull_request_is_sent_back_and_the_agent_merges_the_base_branch(sandbox, tmp_path, monkeypatch):
    item = sandbox.start([lambda: sandbox.write(RIGHT), lambda: "Fixed add()."])
    assert item["pr_number"] == 7

    # Someone else's change to the same lines lands on main first.
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(sandbox.remote), str(other))
    (other / "calc.py").write_text("def add(a, b):\n    # adds two numbers\n    return b + a\n\n\ndef sub(a, b):\n    return a - b\n")
    _git(other, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "add sub")
    _git(other, "push", "-q", "origin", "main")
    main_tip = _git(other, "rev-parse", "HEAD").strip()

    class Host:
        def call(self, method, path):
            return {"state": "open", "mergeable": False, "head": {"sha": "h1"}, "base": {"sha": main_tip, "ref": "main"}}, {}

    monkeypatch.setattr(sync, "code_host", lambda p: Host())
    assert sync.check_conflicts(store.get_project("demo")) == 1
    queued = store.get_item("demo", "1")
    assert queued["status"] == store.READY and queued["conflicted"] and queued["rework"]["source"] == "merge conflict"
    assert "git merge origin/main" in queued["rework"]["feedback"]

    merged = RIGHT + "\n\ndef sub(a, b):\n    return a - b\n"

    def resolve():
        _git(sandbox.work, "fetch", "-q", "origin")
        clash = subprocess.run(["git", "merge", "origin/main"], cwd=sandbox.work, capture_output=True, text=True)
        assert clash.returncode != 0 and "<<<<<<<" in (sandbox.work / "calc.py").read_text()
        (sandbox.work / "calc.py").write_text(merged)
        _git(sandbox.work, "commit", "-qam", "Merge main")

    again = sandbox.start([resolve, lambda: "Merged main and kept both changes."])
    assert again["status"] == store.IN_REVIEW and again["pr_number"] == 7
    branch = again["branch"]
    assert _git(sandbox.remote, "show", f"{branch}:calc.py") == merged
    assert _git(sandbox.remote, "merge-base", branch, "main").strip() == main_tip      # main is fully merged in


def test_related_repositories_are_cloned_read_only_and_the_agent_is_told(sandbox, tmp_path):
    api = tmp_path / "api-src"
    _git(tmp_path, "init", "-q", "-b", "main", str(api))
    (api / "README.md").write_text("# Calc API\nServes POST /add.\n")
    (api / "routes.py").write_text("ADD_ROUTE = '/add'\n")
    for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        _git(api, *args)
    store.update_project("demo", related_repos=[{"url": str(api), "note": "The API this library is served by"},
                                                 {"url": str(tmp_path / "missing"), "note": ""}])
    from agent.tools import files

    def work():
        # The agent can read the sibling through its file tools, but not write there.
        assert "ADD_ROUTE" in files.read_file("../related/api-src/routes.py")
        assert "routes.py" in files.list_dir("../related/api-src")
        with pytest.raises(ValueError, match="read-only"):
            files._resolve("../related/api-src/routes.py")
        with pytest.raises(ValueError):
            files._resolve("../../etc/passwd", reading=True)
        sandbox.write(RIGHT)

    item = sandbox.start([work, lambda: "Fixed add()."])
    assert item["status"] == store.IN_REVIEW
    prompt = sandbox.agent.prompts[0]
    assert "## Related repositories" in prompt and "`../related/api-src/`" in prompt
    assert "The API this library is served by" in prompt and "Serves POST /add." in prompt and "routes.py" in prompt
    assert "missing" not in prompt.split("## Related repositories")[1].split("Here is the code context")[0]
    # Nothing from the sibling leaves the sandbox, and the one that couldn't be cloned is on record.
    assert "api-src" not in sandbox.opened[0]["body"] and sorted(sandbox.branches()) == sorted([item["branch"], "main"])
    note = next(e for e in store.list_events("demo", "1") if e["kind"] == "related")
    assert "api-src" in note["message"] and "couldn't clone missing" in note["message"]


def test_notes_and_project_instructions_reach_the_working_agent(sandbox, monkeypatch):
    from agent import steer
    from agent.tools import shell as shell_tool
    monkeypatch.setattr(steer, "POLL_SECONDS", 0)
    store.update_project("demo", instructions="Never rename public functions.")
    store.add_event("demo", "1", "steer", "note for the agent: early", text="Sent while it was queued.")
    seen = {}

    def work():
        store.add_event("demo", "1", "steer", "note for the agent: mid", text="Keep the argument order.")
        seen["tool"] = shell_tool.shell("echo hi")                 # the next tool call carries the note
        sandbox.write(RIGHT)
        store.add_event("demo", "1", "steer", "note for the agent: late", text="Also update the docstring.")

    item = sandbox.start([work, lambda: "Acted on the note.", lambda: "Description."])
    first = sandbox.agent.prompts[0]
    assert "<project-instructions>\nNever rename public functions.\n</project-instructions>" in first
    assert "Sent while it was queued." in first
    assert seen["tool"].startswith("exit_code=0\nhi") and "Keep the argument order." in seen["tool"] and "note wins" in seen["tool"]
    # A note that arrives when no tool call is left to carry it gets a turn of its own.
    assert any("Also update the docstring." in p and "Act on it now" in p for p in sandbox.agent.prompts)
    told = [e["message"] for e in store.list_events("demo", "1") if e["kind"] == "steered"]
    assert len(told) == 3 and any("Keep the argument order." in t for t in told)
    assert item["status"] == store.IN_REVIEW and item["steer_seen"]
    assert store.get_usage("demo")["runs"] == 1 and store.get_usage("demo")["input_tokens"] == item["tokens"]["input_tokens"]
    assert steer.pending(force=True) == []                          # stopped with the run


def _related_remote(tmp_path, name="api"):
    remote, seed = tmp_path / f"{name}.git", tmp_path / f"{name}-seed"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    _git(tmp_path, "init", "-q", "-b", "main", str(seed))
    (seed / "routes.py").write_text("ADD_ROUTE = '/add'\n")
    for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"], ["push", "-q", str(remote), "main"]):
        _git(seed, *args)
    return remote


def test_a_change_that_spans_repositories_opens_linked_pull_requests(sandbox, tmp_path):
    from agent.tools import files
    api = _related_remote(tmp_path)
    docs = _related_remote(tmp_path, "docs")
    store.update_project("demo", related_repos=[{"url": str(api), "note": "The API", "writable": True},
                                                 {"url": str(docs), "note": "Docs"}])
    related = tmp_path / "related"

    def work():
        files.write_file("../related/api/routes.py", "ADD_ROUTE = '/sum'\n")          # allowed: the project said so
        with pytest.raises(ValueError):
            files._resolve("../related/docs/routes.py")                              # still read-only
        with pytest.raises(ValueError):
            files._resolve("../related/api/.git/config")
        sandbox.write(RIGHT)                                                         # the main repo's side; api left uncommitted

    def commit_api():
        _git(related / "api", "commit", "-qam", "Rename the route")

    item = sandbox.start([work, commit_api, lambda: "Renamed the route in both."])
    first, fix = sandbox.agent.prompts[0], sandbox.agent.prompts[1]
    assert "YOU MAY CHANGE THIS ONE" in first and "You may change api" in first
    assert "uncommitted changes in ../related/api" in fix                            # the gate holds until it is committed
    branch = item["branch"]
    assert _git(api, "show", f"{branch}:routes.py") == "ADD_ROUTE = '/sum'\n"         # pushed under the same branch name
    assert _git(docs, "branch", "--format=%(refname:short)").split() == ["main"]
    linked, main = sandbox.opened
    assert linked["head"] == branch and linked["base"] == "main" and "merge them together" in linked["body"]
    assert "**Linked pull requests**" in main["body"] and "https://github.com/acme/demo/pull/7" in main["body"]
    assert item["status"] == store.IN_REVIEW and [l["branch"] for l in item["linked_prs"]] == [branch]


def test_linked_pull_requests_wait_at_the_review_gate_with_the_main_one(sandbox, tmp_path, monkeypatch):
    from agent.tools import files
    api = _related_remote(tmp_path)
    store.update_project("demo", approve_before_pr=True, related_repos=[{"url": str(api), "writable": True}])

    def work():
        files.write_file("../related/api/routes.py", "ADD_ROUTE = '/sum'\n")
        _git(tmp_path / "related" / "api", "commit", "-qam", "Rename the route")
        sandbox.write(RIGHT)

    item = sandbox.start([work, lambda: "Renamed."])
    assert sandbox.opened == [] and item["pending_pr"]["linked"][0]["branch"] == item["branch"]
    assert _git(api, "show", f"{item['branch']}:routes.py") == "ADD_ROUTE = '/sum'\n"  # the work is safe on GitHub meanwhile

    monkeypatch.setattr(sync, "code_host", lambda project: github.GitHub("acme/demo", "t"))
    sync.open_pending_pr(store.get_project("demo"), item, "approved")
    assert len(sandbox.opened) == 2 and "**Linked pull requests**" in sandbox.opened[1]["body"]
    assert store.get_item("demo", "1")["linked_prs"][0]["number"] == 7


def test_work_only_in_another_repository_is_refused(sandbox, tmp_path):
    from agent.tools import files
    api = _related_remote(tmp_path)
    store.update_project("demo", related_repos=[{"url": str(api), "writable": True}], max_attempts=1)

    def work():
        files.write_file("../related/api/routes.py", "ADD_ROUTE = '/sum'\n")
        _git(tmp_path / "related" / "api", "commit", "-qam", "Rename the route")

    item = sandbox.start([work])
    assert item["status"] == store.FAILED and "only changed api" in item["error"]
    assert _git(api, "branch", "--format=%(refname:short)").split() == ["main"] and sandbox.opened == []


def test_trimming_the_conversation_also_drops_the_thinking_bound_to_it():
    """Newer Claude models reject a replayed thinking block once the messages before it have changed."""
    from types import SimpleNamespace

    from agent.coding_agent import ThinkingSafeWindow, build_agent

    def thinking(n):
        return {"reasoningContent": {"reasoningText": {"text": f"plan {n}", "signature": f"sig{n}"}}}

    def conversation(turns):
        messages = []
        for n in range(turns):
            messages.append({"role": "user", "content": [{"text": f"step {n}"}]})
            messages.append({"role": "assistant", "content": [thinking(n), {"text": f"did {n}"}]})
        return messages

    has_thinking = lambda messages: any("reasoningContent" in b for m in messages for b in m["content"])
    window = ThinkingSafeWindow(window_size=6)

    short = SimpleNamespace(messages=conversation(3))
    window.apply_management(short)
    assert len(short.messages) == 6 and has_thinking(short.messages)          # nothing cut: thinking is replayed as it was

    long = SimpleNamespace(messages=conversation(5))
    window.apply_management(long)
    assert len(long.messages) == 6 and long.messages[0]["content"] == [{"text": "step 2"}]
    assert not has_thinking(long.messages)
    assert [m["content"] for m in long.messages if m["role"] == "assistant"] == [[{"text": f"did {n}"}] for n in (2, 3, 4)]

    assert isinstance(build_agent("us.anthropic.claude-sonnet-5", quiet=True).conversation_manager, ThinkingSafeWindow)

    # With the first message pinned it is kept, and the thinking left behind the cut still goes.
    pinned = SimpleNamespace(messages=conversation(5))
    window = ThinkingSafeWindow(window_size=6, pin_first=1)
    window.apply_management(pinned)
    assert [m["content"] for m in pinned.messages if m["role"] == "user"] == [[{"text": f"step {n}"}] for n in (0, 2, 3, 4)]
    assert [m["content"] for m in pinned.messages if m["role"] == "assistant"] == [[{"text": f"did {n}"}] for n in (2, 3, 4)]
    assert not has_thinking(pinned.messages)
    # Nothing cut, nothing stripped: a conversation that fits replays its thinking as it was.
    fits = SimpleNamespace(messages=conversation(3))
    window.apply_management(fits)
    assert len(fits.messages) == 6 and has_thinking(fits.messages)
    # An overflow shortens old tool results in place, which changes what the thinking was signed against.
    overflow = SimpleNamespace(messages=conversation(2))
    overflow.messages[2]["content"] = [{"toolResult": {"toolUseId": "t", "status": "success", "content": [{"text": "x" * 5000}]}}]
    ThinkingSafeWindow(pin_first=1).reduce_context(overflow, RuntimeError("the context is too long"))
    assert overflow.messages[0]["content"] == [{"text": "step 0"}] and not has_thinking(overflow.messages)


def test_a_conversation_without_thinking_is_left_as_it_is_and_trimmed_as_the_library_trims_it():
    """A GPT model's answers hold no thinking blocks (measured): there is nothing to remove, and the window is the library's own."""
    import copy
    from types import SimpleNamespace

    from strands.agent.conversation_manager import SlidingWindowConversationManager

    from agent.coding_agent import ThinkingSafeWindow, strip_thinking

    def conversation(turns, result="calc.py"):
        messages = []
        for n in range(turns):
            messages += [{"role": "user", "content": [{"text": f"step {n}"}]},
                         {"role": "assistant", "content": [{"toolUse": {"toolUseId": f"call-{n}", "name": "look", "input": {}}}]},
                         {"role": "user", "content": [{"toolResult": {"toolUseId": f"call-{n}", "status": "success", "content": [{"text": result}]}}]},
                         {"role": "assistant", "content": [{"text": f"did {n}"}]}]
        return messages

    # Nothing to strip: every message is the object it was, with the content it had. Also one with no content at all.
    messages = conversation(3) + [{"role": "assistant", "content": []}, {"role": "user"}]
    same, contents = copy.deepcopy(messages), [message.get("content") for message in messages]
    assert strip_thinking(messages) is None and messages == same
    assert all(message.get("content") is content for message, content in zip(messages, contents))
    strip_thinking([])

    def managed(window, messages, error=None, apply=True):
        agent = SimpleNamespace(messages=copy.deepcopy(messages))
        window.apply_management(agent) if apply else window.reduce_context(agent, error)
        return agent.messages

    for pin in (0, 1):
        ours, theirs = (lambda: ThinkingSafeWindow(window_size=8, pin_first=pin)), (lambda: SlidingWindowConversationManager(window_size=8, pin_first=pin))
        fits = conversation(2)
        assert managed(ours(), fits) == fits                                             # within the window: untouched
        trimmed = managed(ours(), conversation(5))                                       # past it: cut where the library cuts, nothing else
        assert trimmed == managed(theirs(), conversation(5)) and len(trimmed) < 20
        assert [message["content"] for message in trimmed[-8:]] == [message["content"] for message in conversation(5)[-8:]]
        # An overflow: old tool results are shortened, or the oldest turn goes, as the library decides.
        long = conversation(3, result="x" * 5000)
        overflow = RuntimeError("the context is too long")
        assert managed(ours(), long, overflow, apply=False) == managed(theirs(), long, overflow, apply=False) != long
        # Asked to reduce a conversation too short to cut: nothing happens, and nothing is raised.
        short = conversation(1)[:1]
        assert managed(ours(), short, apply=False) == managed(theirs(), short, apply=False)


def _answer(messages, prompt, calls):
    """Append one prompt and the agent's answer to it, shaped like a coding run: `calls` tool calls, each
    with its thinking and its result, then the reply."""
    def thinking(n):
        return {"reasoningContent": {"reasoningText": {"text": f"plan {n}", "signature": f"sig{n}"}}}

    turn = sum(1 for m in messages if "text" in m["content"][0] and m["role"] == "user")
    messages.append({"role": "user", "content": [{"text": prompt}]})
    for n in range(calls):
        call = f"tool-{turn}-{n}"
        messages.append({"role": "assistant", "content": [thinking(n), {"toolUse": {"toolUseId": call, "name": "shell", "input": {"command": "ls"}}}]})
        messages.append({"role": "user", "content": [{"toolResult": {"toolUseId": call, "status": "success", "content": [{"text": "calc.py"}]}}]})
    messages.append({"role": "assistant", "content": [thinking(calls), {"text": f"answered: {prompt}"}]})


def test_the_issue_stays_in_the_conversation_through_every_trim():
    """A coding run's first answer is longer than the window, so the first message (the issue and its code
    context) was cut before the fix rounds, the review rounds and the pull request description."""
    from agent.coding_agent import build_agent

    agent = build_agent("us.anthropic.claude-fable-5-2", quiet=True)
    window = agent.conversation_manager.window_size
    issue = [{"text": "Resolve this issue.\n<issue>add() returns the wrong result</issue>"}]
    starts = []
    for prompt, calls in ((issue[0]["text"], 30), ("The checks failed. Fix round 1 of 5.", 12), ("The reviewer found a problem.", 25)):
        _answer(agent.messages, prompt, calls)
        assert len(agent.messages) > window                             # 62 messages, then 66 and 79
        agent.conversation_manager.apply_management(agent)             # what the library does when a prompt is answered
        assert agent.messages[0]["role"] == "user" and agent.messages[0]["content"] == issue
        assert len(agent.messages) <= window + 1 and agent.messages[-1]["content"] == [{"text": f"answered: {prompt}"}]
        assert not any("reasoningContent" in block for m in agent.messages for block in m["content"])
        # What is left is still a conversation the model takes: every tool result follows its call.
        for index, message in enumerate(agent.messages):
            for block in message["content"]:
                if "toolResult" in block:
                    asked = [b["toolUse"]["toolUseId"] for b in agent.messages[index - 1]["content"] if "toolUse" in b]
                    assert block["toolResult"]["toolUseId"] in asked
        starts.append((agent.messages[1]["role"], next(iter(agent.messages[1]["content"][0]))))
    # When the cut falls inside an answer, the issue is followed by a tool call. When the whole answer fits, it
    # is followed by that answer's prompt: two user messages in a row, which Bedrock takes.
    assert starts == [("assistant", "toolUse"), ("user", "text"), ("assistant", "toolUse")]


def test_a_pinned_message_is_sent_to_bedrock_without_the_mark_that_pins_it():
    """The library pins a message by writing `metadata` on it. Bedrock rejects a message with any key but
    `role` and `content`, so the mark must not reach the request."""
    from botocore.validate import ParamValidator

    from agent.coding_agent import build_agent

    agent = build_agent("us.anthropic.claude-fable-5-2", quiet=True)
    _answer(agent.messages, "Resolve this issue.", 30)
    agent.conversation_manager.apply_management(agent)
    _answer(agent.messages, "The checks failed.", 2)
    assert agent.messages[0]["metadata"] == {"custom": {"pinned": True}}       # how the library keeps it through later trims

    request = agent.model.format_request(agent.messages, agent.tool_registry.get_all_tool_specs(), [{"text": agent.system_prompt}])
    assert len(request["messages"]) == len(agent.messages) and request["messages"][0]["content"][0] == {"text": "Resolve this issue."}
    assert all(set(message) == {"role", "content"} for message in request["messages"])
    # The whole request against the API's own definition of it, which is what refuses an unknown key.
    converse_stream = agent.model.client.meta.service_model.operation_model("ConverseStream").input_shape
    assert ParamValidator().validate(request, converse_stream).generate_report() == ""
    unformatted = {**request, "messages": agent.messages}
    assert 'Unknown parameter in messages[0]: "metadata"' in ParamValidator().validate(unformatted, converse_stream).generate_report()


def test_three_prompts_through_the_agent_library_keep_the_issue_and_count_every_call_once():
    """The real agent loop, with Bedrock's answers scripted: 24 tool calls and a reply to each prompt, every
    model call reporting what a call with caching on does."""
    from strands import tool

    from agent import coding_agent
    from agent.events import client_events, new_usage, total_tokens

    @tool
    def look() -> str:
        """Look at the code."""
        return "calc.py"

    agent, requests = coding_agent.build_agent("us.anthropic.claude-fable-5-2", tools=[look], quiet=True), []

    def converse_stream(**request):
        requests.append(request)
        call = len(requests)
        last = call % 25 == 0
        block = [{"contentBlockDelta": {"delta": {"text": "done"}, "contentBlockIndex": 0}}] if last else [
            {"contentBlockStart": {"start": {"toolUse": {"toolUseId": f"call-{call}", "name": "look"}}, "contentBlockIndex": 0}},
            {"contentBlockDelta": {"delta": {"toolUse": {"input": "{}"}}, "contentBlockIndex": 0}}]
        return {"stream": iter([{"messageStart": {"role": "assistant"}}, *block, {"contentBlockStop": {"contentBlockIndex": 0}},
                                {"messageStop": {"stopReason": "end_turn" if last else "tool_use"}},
                                {"metadata": {"usage": {**CACHED_CALL, "totalTokens": 14932}, "metrics": {"latencyMs": 1}}}])}

    agent.model.client.converse_stream = converse_stream

    async def ask(prompt):
        usage = new_usage()
        async for event in coding_agent.stream(agent, prompt):
            list(client_events(event, usage))
        return usage

    for asked, prompt in enumerate(("Resolve this issue.", "The checks failed.", "Write the pull request description."), 1):
        usage = asyncio.run(ask(prompt))
        assert len(requests) == 25 * asked
        assert total_tokens(usage) == 25 * 14932 and usage["cache_read_tokens"] == 25 * 14887 and usage["cache_write_tokens"] == 25 * 37
        assert len(agent.messages) <= 41 and agent.messages[0]["content"] == [{"text": "Resolve this issue."}]     # 51 before the trim
    # The issue led every request after the first trim too, and none carried the mark that pins it.
    assert all(request["messages"][0]["content"][0] == {"text": "Resolve this issue."} for request in requests)
    assert all(set(message) == {"role", "content"} for request in requests for message in request["messages"])
    assert agent.messages[0]["metadata"]["custom"]["pinned"] is True


def test_every_agent_caches_its_prompt_and_keeps_doing_so_when_asked_to_stream_less(monkeypatch):
    """Without caching every model call paid full price for the whole conversation."""
    from types import SimpleNamespace

    from strands.models.model import CacheConfig

    from agent import coding_agent

    def cached(model):
        return model.get_config().get("cache_config") == CacheConfig(strategy="auto")

    assert cached(coding_agent.bedrock_model("us.anthropic.claude-fable-5-2"))
    assert cached(coding_agent.bedrock_model("some.other-model", 2))
    agent = coding_agent.build_agent("us.anthropic.claude-fable-5-2", quiet=True)
    assert cached(agent.model)

    # The request marks where the cached prefix ends: after the system prompt (which the tool definitions
    # come before) and at the end of the conversation so far.
    agent.messages.append({"role": "user", "content": [{"text": "Resolve this issue."}]})
    request = agent.model.format_request(agent.messages, agent.tool_registry.get_all_tool_specs(), [{"text": agent.system_prompt}])
    point = {"cachePoint": {"type": "default"}}
    assert request["system"][-1] == point and request["messages"][-1]["content"][-1] == point
    assert request["additionalModelRequestFields"] == coding_agent.LIVE_STREAM_FIELDS[0]
    # A model that takes no cache points is sent none.
    other = coding_agent.bedrock_model("meta.llama3-70b-instruct-v1:0", 2)
    plain = other.format_request(agent.messages, None, [{"text": "Be brief."}])
    assert "cachePoint" not in str(plain)

    # A model that refused what it was asked to stream is replaced: the new one caches too.
    refusal = RuntimeError("An error occurred (ValidationException) when calling the ConverseStream operation: "
                           "thinking.type: adaptive thinking is not supported on this model")
    picky = SimpleNamespace(model=coding_agent.bedrock_model("anthropic.claude-old"), messages=[])
    for level in (1, 2):
        before = picky.model
        assert coding_agent._ask_for_less(picky, refusal, [])
        assert picky.model is not before and cached(picky.model)
        assert picky.model.get_config().get("additional_request_fields") == coding_agent.LIVE_STREAM_FIELDS[level]


OPAQUE_ARN = "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/k3xq9d2mzp7a"
GPT_IDS = ("openai.gpt-6.2-sol", "us.openai.gpt-6.2-sol", "global.openai.gpt-5.4",
           "arn:aws:bedrock:us-east-1::foundation-model/openai.gpt-6.2-sol",
           "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.openai.gpt-6.2-sol")


def test_the_provider_is_read_from_the_model_id_and_only_an_id_naming_another_one_changes_what_is_sent():
    from agent.coding_agent import provider_of, takes_claude_fields

    assert [provider_of(model_id) for model_id in GPT_IDS] == ["openai"] * len(GPT_IDS)
    for model_id in ("anthropic.claude-old", "us.anthropic.claude-sonnet-5", "eu.anthropic.claude-sonnet-5", "apac.anthropic.claude-sonnet-5",
                     "global.anthropic.claude-fable-5-2", "US.Anthropic.Claude-Sonnet-5", "jp.anthropic.claude-sonnet-5",
                     "xx.anthropic.claude-sonnet-5",                       # a geography this code has not heard of
                     "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-5",
                     "arn:aws:bedrock:eu-west-1:123456789012:inference-profile/eu.anthropic.claude-sonnet-5"):
        assert provider_of(model_id) == "anthropic" and takes_claude_fields(model_id), model_id
    assert provider_of("eu.openai.gpt-5.4") == provider_of("apac.openai.gpt-5.4") == "openai"
    assert provider_of("meta.llama3-70b-instruct-v1:0") == "meta" and provider_of("us.amazon.nova-lite-v1:0") == "amazon"
    assert not any(takes_claude_fields(model_id) for model_id in (*GPT_IDS, "meta.llama3-70b-instruct-v1:0", "us.amazon.nova-lite-v1:0"))
    # A name that says nothing about the model behind it: no provider, and asked as it always was.
    for model_id in (OPAQUE_ARN, "arn:aws:bedrock:us-east-1:123456789012:provisioned-model/abc123", "m", "us", ""):
        assert provider_of(model_id) is None and takes_claude_fields(model_id), model_id


def test_claude_is_asked_exactly_as_before_and_a_gpt_model_is_sent_nothing_only_claude_takes():
    """Claude's own request fields were sent to every model, and Bedrock had to refuse them before a model of
    another provider was asked properly. `global.openai.gpt-5.4` does not even refuse them (measured): it ran
    silent on the short timeout."""
    from types import SimpleNamespace

    from botocore.config import Config
    from strands import tool
    from strands.models import BedrockModel
    from strands.models.model import CacheConfig

    from agent import coding_agent

    @tool
    def look() -> str:
        """Look at the code."""
        return "calc.py"

    def request(model_id, model=None):
        """The request an agent on this model sends for its first prompt (or the one `model` would send in its place)."""
        agent = coding_agent.build_agent(model_id, tools=[look], system_prompt="Be brief.", quiet=True)
        messages = [{"role": "user", "content": [{"text": "Resolve this issue."}]}]
        sent = (model or agent.model).format_request(messages, agent.tool_registry.get_all_tool_specs(), [{"text": agent.system_prompt}])
        return agent.model, sent

    # Claude: the model this function built before it knew of providers, written out here in full.
    live = {"thinking": {"type": "adaptive", "display": "summarized"}, "anthropic_beta": ["fine-grained-tool-streaming-2025-05-14"]}
    before = BedrockModel(model_id="us.anthropic.claude-sonnet-5", boto_client_config=Config(read_timeout=120, connect_timeout=10),
                          cache_config=CacheConfig(strategy="auto"), additional_request_fields=live)
    model, sent = request("us.anthropic.claude-sonnet-5")
    assert model.get_config() == before.get_config() == coding_agent.bedrock_model("us.anthropic.claude-sonnet-5").get_config()
    assert model.get_config()["additional_request_fields"] == live and model.get_config()["cache_config"] == CacheConfig(strategy="auto")
    assert model.get_config()["max_tokens"] > coding_agent.FALLBACK_MAX_TOKENS
    assert (model.client.meta.config.read_timeout, model.client.meta.config.connect_timeout) == (120, 10)
    assert sent == request("us.anthropic.claude-sonnet-5", before)[1]
    assert sent["additionalModelRequestFields"] == live and str(sent).count("cachePoint") == 2

    # GPT, however the id is written and whatever level is asked for: nothing of Claude's, no cache point (Bedrock
    # caches these models by itself), a connection that waits, and an output limit.
    for model_id in GPT_IDS:
        model, sent = request(model_id)
        config = model.get_config()
        assert "additional_request_fields" not in config and "additionalModelRequestFields" not in sent, model_id
        assert not any(word in str(sent) for word in ("thinking", "anthropic_beta", "cachePoint")), model_id
        assert model.client.meta.config.read_timeout == coding_agent.QUIET_READ_TIMEOUT_SECONDS == 900
        assert sent["inferenceConfig"]["maxTokens"] == config["max_tokens"] >= coding_agent.FALLBACK_MAX_TOKENS
        assert sent["toolConfig"]["tools"][0]["toolSpec"]["name"] == "look" and sent["modelId"] == model_id
        for level in (0, 1, 2):
            assert coding_agent.bedrock_model(model_id, level).get_config() == config
    # A GPT model the library has no data on gets the same output limit as any other such model.
    assert coding_agent.bedrock_model("us.openai.gpt-not-released-yet").get_config()["max_tokens"] == coding_agent.FALLBACK_MAX_TOKENS

    # An id that names no provider is asked for everything, as it always was, and stepped down when it refuses:
    # with the words Bedrock really used for `us.openai.gpt-6.2-sol`.
    hidden = SimpleNamespace(model=coding_agent.bedrock_model(OPAQUE_ARN), messages=[{"role": "user", "content": [{"text": "doubled"}]}])
    assert hidden.model.get_config()["additional_request_fields"] == live and hidden.model.client.meta.config.read_timeout == 120
    refusal = RuntimeError("An error occurred (ValidationException) when calling the ConverseStream operation: "
                           "The model returned the following errors: Unknown parameter: 'anthropic_beta'.")
    for level in (1, 2):
        assert coding_agent._ask_for_less(hidden, refusal, []) and hidden.messages == []
        assert hidden.model.get_config().get("additional_request_fields") == coding_agent.LIVE_STREAM_FIELDS[level]
    assert hidden.model.client.meta.config.read_timeout == 900 and not coding_agent._ask_for_less(hidden, refusal, [])


# What Bedrock answered when `global.openai.gpt-5.4` was sent a cache point (measured): not a validation error.
NO_CACHE_POINTS = "You invoked an unsupported model or your request did not allow prompt caching. See the documentation for more information."


def test_a_model_that_refuses_cache_points_is_asked_again_without_them_and_the_run_goes_on(monkeypatch):
    """The real agent loop on a GPT model, with Bedrock's answers scripted: a request that holds a cache point is
    refused as Bedrock refuses it, any other gets a tool call and then a reply."""
    from types import SimpleNamespace

    from botocore.exceptions import ClientError
    from strands import tool
    from strands.models.model import CacheConfig

    from agent import coding_agent
    from agent.events import client_events, new_usage

    @tool
    def look() -> str:
        """Look at the code."""
        return "calc.py"

    requests, build = [], coding_agent.bedrock_model

    def scripted(*args, **kwargs):
        """A model whose calls never leave this process, also when the step-down builds a new one."""
        model = build(*args, **kwargs)
        model.client.converse_stream = converse_stream
        return model

    def converse_stream(**request):
        requests.append(request)
        if "cachePoint" in str(request):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": NO_CACHE_POINTS}}, "ConverseStream")
        answered = any("toolResult" in block for block in request["messages"][-1]["content"])
        block = [{"contentBlockDelta": {"delta": {"text": "done"}, "contentBlockIndex": 0}}] if answered else [
            {"contentBlockStart": {"start": {"toolUse": {"toolUseId": f"call-{len(requests)}", "name": "look"}}, "contentBlockIndex": 0}},
            {"contentBlockDelta": {"delta": {"toolUse": {"input": "{}"}}, "contentBlockIndex": 0}}]
        return {"stream": iter([{"messageStart": {"role": "assistant"}}, *block, {"contentBlockStop": {"contentBlockIndex": 0}},
                                {"messageStop": {"stopReason": "end_turn" if answered else "tool_use"}},
                                {"metadata": {"usage": {"inputTokens": 80, "outputTokens": 18, "totalTokens": 98}, "metrics": {"latencyMs": 1}}}])}

    monkeypatch.setattr(coding_agent, "bedrock_model", scripted)

    async def ask(agent, prompt):
        usage, said = new_usage(), []
        async for event in coding_agent.stream(agent, prompt):
            said += [e["type"] if e["type"] != "text" else e["text"] for e in client_events(event, usage)]
        return said, usage

    agent = coding_agent.build_agent("global.openai.gpt-5.4", tools=[look], system_prompt="Be brief.", quiet=True)
    assert asyncio.run(ask(agent, "Hello."))[0] == ["tool_call", "tool_result", "done"] and len(requests) == 2     # as the library is: no points, no refusal
    # The pinned library places no cache point for a GPT model. One that did would send what this configuration sends.
    agent.model.update_config(cache_config=CacheConfig(strategy="anthropic"))
    del requests[:], agent.messages[:]

    said, usage = asyncio.run(ask(agent, "Resolve this issue."))
    assert said == ["tool_call", "tool_result", "done"]                                # nothing repeated to the caller
    assert ["cachePoint" in str(request) for request in requests] == [True, False, False]
    assert [message["role"] for message in agent.messages] == ["user", "assistant", "user", "assistant"]     # the prompt is there once
    assert agent.messages[0]["content"] == [{"text": "Resolve this issue."}]
    assert requests[1]["messages"] == [{"role": "user", "content": [{"text": "Resolve this issue."}]}]
    config = agent.model.get_config()
    assert "cache_config" not in config and "additional_request_fields" not in config
    assert config["max_tokens"] == requests[1]["inferenceConfig"]["maxTokens"] and agent.model.client.meta.config.read_timeout == 900
    assert usage == {"input_tokens": 160, "output_tokens": 36, "cache_read_tokens": 0, "cache_write_tokens": 0}     # the refused call cost nothing
    # The run continues on that model: the next prompt is not refused, and nothing is rebuilt.
    model = agent.model
    assert asyncio.run(ask(agent, "The checks failed."))[0] == ["tool_call", "tool_result", "done"]
    assert agent.model is model and len(requests) == 5 and not any("cachePoint" in str(request) for request in requests[1:])

    # The same through `invoke`, for a refusal that comes as a validation error.
    class Refusing:
        def __init__(self, model_id, error):
            self.model, self.messages, self.error, self.calls = build(model_id), [], error, 0

        async def invoke_async(self, prompt):
            self.calls += 1
            self.messages.append({"role": "user", "content": [{"text": prompt}]})      # as the library does before calling the model
            if self.model.get_config().get("cache_config"):
                raise RuntimeError(self.error) from ValueError("inner")
            return "ok"

    validation = ("An error occurred (ValidationException) when calling the ConverseStream operation: "
                  "messages.0.content.1: cachePoint is not supported by this model")
    agent = Refusing("us.openai.gpt-6.2-sol", validation)
    assert asyncio.run(coding_agent.invoke(agent, "go")) == "ok" and agent.calls == 2 and len(agent.messages) == 1
    assert "cache_config" not in agent.model.get_config()

    # Claude takes cache points, and an id that names no provider is treated as Claude: there the error is not
    # worked around. Nor is any other error, on any model.
    denied = f"An error occurred (AccessDeniedException) when calling the ConverseStream operation: {NO_CACHE_POINTS}"
    for model_id, error in (("us.anthropic.claude-sonnet-5", denied), (OPAQUE_ARN, validation),
                            ("us.openai.gpt-6.2-sol", "An error occurred (ThrottlingException) when calling the ConverseStream operation: slow down"),
                            ("us.openai.gpt-6.2-sol", "An error occurred (AccessDeniedException) when calling the ConverseStream operation: "
                                                      "User is not authorized to perform: bedrock:InvokeModelWithResponseStream")):
        agent = Refusing(model_id, error)
        with pytest.raises(RuntimeError) as raised:
            asyncio.run(coding_agent.invoke(agent, "go"))
        assert str(raised.value) == error and agent.calls == 1 and agent.model.get_config()["cache_config"] == CacheConfig(strategy="auto")
    # A model already without cache points has nothing left to give up.
    bare = SimpleNamespace(model=build("us.openai.gpt-6.2-sol", cache=False), messages=[])
    assert not coding_agent._ask_for_less(bare, RuntimeError(denied), []) and not coding_agent._ask_for_less(bare, RuntimeError(validation), [])


def test_every_model_gets_an_output_limit_and_a_cut_off_response_does_not_fail_the_run(monkeypatch):
    """A model the agent library has no data on was sent without an output limit, so Bedrock
    applied a small one and any long tool call ended the attempt with MaxTokensReachedException."""
    import asyncio

    from strands.types.exceptions import MaxTokensReachedException

    from agent.coding_agent import FALLBACK_MAX_TOKENS, bedrock_model

    # A model the installed library has never heard of gets the fallback; one it knows keeps its own, larger limit.
    # (Which models it knows depends on the library's version: Claude Fable 5.2 is unknown to some, known to others.)
    assert bedrock_model("us.anthropic.claude-not-released-yet").get_config()["max_tokens"] == FALLBACK_MAX_TOKENS
    assert bedrock_model("us.anthropic.claude-fable-5-2").get_config()["max_tokens"] >= FALLBACK_MAX_TOKENS
    assert bedrock_model("us.anthropic.claude-sonnet-5").get_config()["max_tokens"] > FALLBACK_MAX_TOKENS   # a known model keeps its own

    class CutOff:
        def __init__(self, cutoffs):
            self.cutoffs, self.prompts = cutoffs, []

        async def stream_async(self, prompt):
            self.prompts.append(prompt)
            if len(self.prompts) <= self.cutoffs:
                raise MaxTokensReachedException("Model stopped generating due to maximum token limit.")
            yield {"event": {"contentBlockDelta": {"delta": {"text": "done in smaller steps"}}}}

    monkeypatch.setattr(factory_run.store, "add_event", lambda *a, **k: None)
    run = factory_run.Run({"project": {"id": "demo", "model_id": "m"}, "item": {"item_id": "1"}, "lock": {"owner": "o", "fence": 1}})
    agent = CutOff(cutoffs=2)
    assert asyncio.run(run.ask(agent, "do the task")) == "done in smaller steps"
    assert agent.prompts == ["do the task", factory_run.CUTOFF_PROMPT, factory_run.CUTOFF_PROMPT]
    assert [e["kind"] for e in run.transcript if e.get("type") == "status"] == ["cutoff", "cutoff"]
    with pytest.raises(MaxTokensReachedException):                 # but not forever
        asyncio.run(run.ask(CutOff(cutoffs=99), "do the task"))


def test_the_agent_edits_part_of_a_file_instead_of_rewriting_it(tmp_path, monkeypatch):
    from agent.tools import files

    monkeypatch.setattr(workspace, "WORKSPACE_ROOT", tmp_path)
    (tmp_path / "app.js").write_text("const A = 1;\nconst B = 2;\nconst C = 2;\n")
    assert files.edit_file("app.js", "const B = 2;", "const B = 20;").startswith("edited app.js")
    assert (tmp_path / "app.js").read_text() == "const A = 1;\nconst B = 20;\nconst C = 2;\n"
    assert "appears 2 times" in files.edit_file("app.js", " = 2", " = 3")           # ambiguous: nothing changes
    assert "was not found" in files.edit_file("app.js", "const D", "x")
    assert "does not exist" in files.edit_file("new.js", "a", "b")
    assert (tmp_path / "app.js").read_text() == "const A = 1;\nconst B = 20;\nconst C = 2;\n"
    with pytest.raises(ValueError, match="escapes"):
        files.edit_file("../outside.txt", "a", "b")


# ---- the baseline is reused between runs on the same code (agent/baseline.py) ----

@pytest.fixture
def counted(sandbox, tmp_path, monkeypatch):
    """The sandbox, in a deployment that can share check results, counting every check that really runs.
    `counted.run(item, change)` works an item in a fresh workspace, as a new sandbox would, and returns
    (the item, the checks that ran before the agent started)."""
    from agent import checks

    monkeypatch.setenv("FACTORY_IMAGE_ID", "build-1")
    ran, real = [], checks.run
    monkeypatch.setattr(checks, "run", lambda command, cwd, timeout, name="": ran.append(name) or real(command, cwd, timeout, name))

    def run(item_id, text):
        work = tmp_path / f"workspace-{item_id}"
        monkeypatch.setattr(workspace, "WORKSPACE_ROOT", work)
        monkeypatch.setattr(factory_run, "repo_ready", False)
        if item_id not in sandbox.tracker.issues:
            sandbox.tracker.add(int(item_id), f"change {item_id}", "Another change.")
        del ran[:]
        before = []

        def change():
            before.extend(ran)
            (work / "calc.py").write_text(text)
            _git(work, "commit", "-qam", f"change {item_id}")

        return sandbox.start([change, lambda: "Description."], item_id=item_id), before

    sandbox.run, sandbox.ran = run, ran
    return sandbox


def _baseline(item_id):
    return next(e for e in store.list_events("demo", item_id) if e["kind"] == "baseline")


def test_a_run_on_code_an_earlier_run_verified_does_not_run_the_checks_again_first(counted):
    first, before = counted.run("1", RIGHT)
    assert before == ["compile", "test"] and "reused" not in _baseline("1")["message"]     # nothing known yet: both ran
    assert first["status"] == store.IN_REVIEW
    # How long the sandbox took to get ready is on the record: the clone, and each install command.
    ready = next(e for e in store.list_events("demo", "1") if e["kind"] == "setup")
    assert ready["message"].startswith("cloned in ") and "clone_seconds" in ready["data"] and ready["data"]["installs"] == []

    # The pull request is squash-merged while up to date: main now holds the very files that were verified.
    _git(counted.remote, "update-ref", "refs/heads/main", f"refs/heads/{first['branch']}")
    second, before = counted.run("2", RIGHT + "# more\n")
    assert before == []                                                                    # the agent started straight away
    event = _baseline("2")
    assert event["message"] == "2 checks (.cloudagent/factory.json); already failing: none; all reused from item 1's verified work on the same code"
    assert event["data"]["reused"]["checks"] == ["compile", "test"] and all(c["reused"] and c["passed"] for c in event["data"]["checks"])
    # The work itself is still checked for real, and the pull request says so as before.
    assert counted.ran == ["compile", "test"] and second["status"] == store.IN_REVIEW
    assert "| passed |" in counted.opened[-1]["body"]


def test_two_runs_from_the_same_commit_share_one_baseline_and_other_code_does_not(counted):
    _, before = counted.run("1", RIGHT)
    assert before == ["compile", "test"]
    _, before = counted.run("2", RIGHT + "# other\n")          # main hasn't moved: the first run's own baseline serves
    assert before == [] and "all reused from item 1's run on the same code" in _baseline("2")["message"]

    seed = counted.work.parent / "seed"
    (seed / "notes.txt").write_text("main moved on\n")
    for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "notes"], ["push", "-q", str(counted.remote), "main"]):
        _git(seed, *args)
    _, before = counted.run("3", RIGHT + "# third\n")
    assert before == ["compile", "test"] and "reused" not in _baseline("3")["message"]


def test_a_remembered_failure_is_run_again_instead_of_being_trusted(counted):
    seed = counted.work.parent / "seed"
    (seed / "test_calc.py").write_text("raise SystemExit('main is broken')\n")
    (seed / "notes.txt").write_text("notes\n")
    for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "break the test"], ["push", "-q", str(counted.remote), "main"]):
        _git(seed, *args)

    first, before = counted.run("1", RIGHT)
    assert before == ["compile", "test"] and "already failing: test" in _baseline("1")["message"]
    assert first["status"] == store.IN_REVIEW                   # the broken test wasn't held against it

    second, before = counted.run("2", RIGHT + "# other\n")
    assert before == ["test"]                                    # the pass is reused; the failure is confirmed, not assumed
    event = _baseline("2")
    assert "already failing: test; compile reused from item 1's run on the same code" in event["message"]
    assert [c["reused"] for c in event["data"]["checks"]] == [True, False] and second["status"] == store.IN_REVIEW


PASSED_BEFORE = "passed on the code as you found it, before any change, so there is no need to run them to find the starting state."
FAILED_BEFORE = "These were already failing before you started"


def _change_main(sandbox, files, remove=()):
    """Someone else's commit lands on main before the agent starts."""
    seed = sandbox.work.parent / "seed"
    for name, text in files.items():
        (seed / name).write_text(text)
    for name in remove:
        (seed / name).unlink()
    for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "change main"],
                 ["push", "-q", str(sandbox.remote), "main"]):
        _git(seed, *args)


def test_the_first_prompt_says_the_checks_passed_before_any_change_whether_they_ran_or_were_reused(counted):
    counted.run("1", RIGHT)
    ran = counted.agent.prompts[0]
    assert f"Every check listed {PASSED_BEFORE}" in ran and FAILED_BEFORE not in ran
    assert ran.index("- test: `") < ran.index("Every check listed") < ran.index("Here is the code context")
    _, before = counted.run("2", RIGHT + "# other\n")
    assert before == [] and f"Every check listed {PASSED_BEFORE}" in counted.agent.prompts[0]      # a reused pass is a pass


def test_the_first_prompt_does_not_call_a_failing_check_passing(sandbox):
    _change_main(sandbox, {"test_calc.py": "raise SystemExit('main is broken')\n"})
    sandbox.start([lambda: sandbox.write(RIGHT), lambda: "Description."])
    task = sandbox.agent.prompts[0]
    assert f"{FAILED_BEFORE}, so they aren't held against you (fix them only if the issue is about them): test" in task
    assert f"Of the checks listed, compile {PASSED_BEFORE}" in task and "Every check listed" not in task


def test_the_first_prompt_does_not_call_a_check_passing_when_its_tool_is_not_installed(sandbox):
    gate = json.loads((sandbox.work.parent / "seed" / ".cloudagent" / "factory.json").read_text())
    gate["checks"].append({"name": "lint", "command": "no-such-linter-in-this-sandbox ."})
    _change_main(sandbox, {".cloudagent/factory.json": json.dumps(gate)})
    item = sandbox.start([lambda: sandbox.write(RIGHT), lambda: "Description."])
    task = sandbox.agent.prompts[0]
    assert "- lint: `no-such-linter-in-this-sandbox .`" in task and item["status"] == store.IN_REVIEW
    assert f"Of the checks listed, compile, test {PASSED_BEFORE}" in task
    assert "Every check listed" not in task and FAILED_BEFORE not in task


def test_the_first_prompt_is_unchanged_when_no_checks_are_detected(sandbox):
    _change_main(sandbox, {}, remove=[".cloudagent/factory.json"])
    sandbox.start([lambda: sandbox.write(RIGHT), lambda: "Description."])
    task = sandbox.agent.prompts[0]
    assert "No checks could be detected for this repo. Verify your change some other way and say how." in task
    assert "passed on" not in task and "run_checks runs them" not in task and FAILED_BEFORE not in task


def test_the_coding_prompt_leaves_the_whole_suite_to_run_checks_and_batches_only_independent_reads(sandbox):
    sandbox.start([lambda: sandbox.write(RIGHT), lambda: "Description."])
    prompt = " ".join(factory_run.CODING_PROMPT.split())
    assert "run only the tests for what you are changing, never the whole suite through shell: run_checks runs" in prompt
    assert "Call run_checks before you finish, in a message of its own after your edits, never beside a call that changes files" in prompt
    assert "Fix what fails and run it again." in prompt
    assert ("several things that change nothing and don't depend on each other (reading files, listing directories, "
            "searching), ask for them in one message. Never edits, or a call that needs an earlier result, that way.") in prompt
    # True of any project: neither prompt names a test runner or a language of its own accord. (The first
    # prompt quotes the project's check commands and its code context, which do; those are cut out.)
    task = sandbox.agent.prompts[0].split("Here is the code context")[0]
    ours = prompt + " " + " ".join(line for line in task.splitlines() if not line.startswith("- "))
    for name in ("pytest", "python", "unittest", "npm", "jest", "node", "cargo", "go test", "gradle", "maven", "tests/", "src/"):
        assert name not in ours.lower(), name


def test_the_baseline_key_covers_everything_a_result_depends_on(counted, tmp_path, monkeypatch):
    from agent import baseline, checks

    counted.run("1", RIGHT)
    root, gate = workspace.WORKSPACE_ROOT, [checks.Check("test", "pytest -q")]
    key = baseline.key(root, ["pip install -e ."], gate, 900)
    assert key == baseline.key(root, ["pip install -e ."], gate, 900)
    others = [baseline.key(root, ["pip install -e .[dev]"], gate, 900), baseline.key(root, ["pip install -e ."], gate, 60),
              baseline.key(root, ["pip install -e ."], [checks.Check("test", "pytest -q -x")], 900)]
    related = workspace.related_root() / "api"
    related.mkdir(parents=True)
    _git(related, "init", "-q", "-b", "main")
    _git(related, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
    others.append(baseline.key(root, ["pip install -e ."], gate, 900))            # a related repository's code changed
    monkeypatch.setenv("FACTORY_IMAGE_ID", "build-2")
    others.append(baseline.key(root, ["pip install -e ."], gate, 900))            # a new deployment of the sandbox
    assert len({key, *others}) == 6
    # Uncommitted edits don't change the key: it describes what is committed, which is why results are
    # only remembered from a clean checkout.
    (root / "calc.py").write_text(WRONG)
    assert baseline.key(root, ["pip install -e ."], gate, 900) == others[-1]
    monkeypatch.delenv("FACTORY_IMAGE_ID")
    assert baseline.key(root, ["pip install -e ."], gate, 900) is None             # an older deployment: nothing is shared


def test_a_baseline_is_not_remembered_from_a_broken_setup_or_past_its_time(counted, monkeypatch):
    from agent import baseline, checks

    counted.run("1", RIGHT)
    root, gate = workspace.WORKSPACE_ROOT, [checks.Check("compile", f"{sys.executable} -m py_compile calc.py")]
    results, origin = baseline.results("demo", "8", "key-a", gate, root, 60, remember_run=False)
    assert results[0].passed and origin is None and store.get_baseline("demo", "key-a") is None

    results, origin = baseline.results("demo", "8", "key-a", gate, root, 60)
    assert origin is None and store.get_baseline("demo", "key-a")["item_id"] == "8"
    del counted.ran[:]
    results, origin = baseline.results("demo", "9", "key-a", gate, root, 60)
    assert counted.ran == [] and results[0].reused and origin["item_id"] == "8" and origin["source"] == "baseline"

    store.table().update_item(Key={"pk": "BASELINE#demo", "sk": "key-a"}, UpdateExpression="SET #t = :t",
                              ExpressionAttributeNames={"#t": "ttl"}, ExpressionAttributeValues={":t": 1})
    assert store.get_baseline("demo", "key-a") is None
    # The table being unreachable costs the saving, never the run.
    monkeypatch.setattr(store, "get_baseline", lambda *a: (_ for _ in ()).throw(RuntimeError("no table")))
    monkeypatch.setattr(store, "put_baseline", lambda *a: (_ for _ in ()).throw(RuntimeError("no table")))
    results, origin = baseline.results("demo", "9", "key-a", gate, root, 60)
    assert results[0].passed and not results[0].reused and origin is None


def test_the_model_is_asked_to_keep_its_stream_alive_and_for_less_when_it_refuses():
    """A newer Claude model sends nothing while it thinks or writes a tool call, so a 120 second read
    timeout killed every long response. The stream is kept moving instead, and the timeout stays short."""
    import asyncio

    from agent import coding_agent

    model = coding_agent.bedrock_model("us.anthropic.claude-fable-5-2")
    assert model.get_config()["additional_request_fields"] == {
        "thinking": {"type": "adaptive", "display": "summarized"}, "anthropic_beta": ["fine-grained-tool-streaming-2025-05-14"]}
    assert model.client.meta.config.read_timeout == 120
    # Asked for nothing, a long response is silent again: that connection has to be patient.
    quiet = coding_agent.bedrock_model("some.other-model", 2)
    assert "additional_request_fields" not in quiet.get_config() and quiet.client.meta.config.read_timeout == 900

    class Picky:
        """An agent whose model refuses some of what it is asked to stream, as Bedrock does: before producing anything."""

        def __init__(self, refuses):
            self.model, self.messages, self.refuses, self.asked = coding_agent.bedrock_model("anthropic.claude-old"), [{"role": "user"}], refuses, []

        def _call(self, prompt):
            fields = self.model.get_config().get("additional_request_fields")
            self.asked.append(fields)
            self.messages.append({"role": "user", "content": [{"text": prompt}]})      # as the library does before calling the model
            if fields and any(key in fields for key in self.refuses):
                raise RuntimeError("An error occurred (ValidationException) when calling the ConverseStream operation: "
                                   "thinking.type: adaptive thinking is not supported on this model") from ValueError("inner")

        async def stream_async(self, prompt):
            self._call(prompt)
            yield {"event": {"contentBlockDelta": {"delta": {"text": "ok"}}}}

        async def invoke_async(self, prompt):
            self._call(prompt)
            return "ok"

    async def collect(agent):
        return [event async for event in coding_agent.stream(agent, "go")]

    # Claude 4.5: no adaptive thinking, but tool input as it is written. One step down, and the conversation isn't doubled.
    agent = Picky(refuses=("thinking",))
    assert len(asyncio.run(collect(agent))) == 1
    assert agent.asked == coding_agent.LIVE_STREAM_FIELDS[:2] and len(agent.messages) == 2
    assert agent.model.client.meta.config.read_timeout == 120
    # A model that takes neither is waited for instead.
    agent = Picky(refuses=("thinking", "anthropic_beta"))
    assert asyncio.run(coding_agent.invoke(agent, "go")) == "ok"
    assert agent.asked == coding_agent.LIVE_STREAM_FIELDS and len(agent.messages) == 2
    assert agent.model.client.meta.config.read_timeout == 900

    # Any other failure is not a refusal: it goes to the caller, and nothing about the model changes.
    class Broken(Picky):
        def _call(self, prompt):
            raise RuntimeError("An error occurred (ThrottlingException) when calling the ConverseStream operation: slow down")

    agent = Broken(refuses=())
    with pytest.raises(RuntimeError, match="ThrottlingException"):
        asyncio.run(collect(agent))
    assert agent.model.get_config()["additional_request_fields"] == coding_agent.LIVE_STREAM_FIELDS[0]


def test_an_agent_low_on_budget_lands_what_works_and_hands_on_the_rest(sandbox):
    """Each scripted model call costs 1,200 tokens. With 3 calls' worth kept back from a budget of 7,200,
    the notice is due after the third call, and what is left is enough to publish."""
    store.update_project("demo", max_tokens=7200, wind_down_turns=3)
    refused = []

    def hand_on():
        sandbox.write(RIGHT)
        return factory_tools.file_follow_up(
            "Make add() accept any number of arguments", kind="prd",
            description="The pull request fixes add() for two numbers. Still to do: accept any number of arguments "
                        "in calc.py, with tests for none, one and many.")

    item = sandbox.start([
        lambda: refused.append(factory_tools.file_follow_up("Later", "x" * 100)) or sandbox.write(WRONG),
        lambda: "still looking",                        # fix round 1: nothing changed
        lambda: "nearly there",                         # fix round 2: the third call, after which the budget is low
        hand_on,                                        # fix round 3 carries the notice
        lambda: "Covers the two-number case only.",
    ])
    assert refused[0].startswith("error: a follow-up is only for when")          # not a way out of an ordinary task
    prompts = sandbox.agent.prompts
    assert [("Budget notice from the factory" in p) for p in prompts] == [False, False, False, True, False]
    # Three calls, and the stand-in reviewer's 55 tokens for each of the three reviews that ran beside failing checks.
    assert "3,765 of its 7,200 tokens" in prompts[3] and "file_follow_up" in prompts[3]
    assert "covers part of the issue" in prompts[4]

    # The smaller change went out as a pull request that says so...
    assert item["status"] == store.IN_REVIEW and item["pr_number"] == 7 and item["follow_up"] == "101"
    body = sandbox.opened[0]["body"]
    assert "**This covers part of the issue.**" in body and "accept any number of arguments" in body
    # ...and the rest is an issue that waits for this one, to be planned, and for a person since plans aren't auto-approved.
    follow_up = sandbox.tracker.issues["101"]
    assert follow_up.title == "Make add() accept any number of arguments" and follow_up.labels == ["prd", board.PROPOSED]
    assert follow_up.body.endswith("\n\n---\nFollow-up to #1: the agent working that issue ran low on its token budget, landed "
                                   "the part that works in https://github.com/acme/demo/pull/7, and left this.")
    # It waits through a link in the tracker and no line of the description, set before the label that hands it over went on.
    assert 'depends on' not in follow_up.body.lower()
    assert sandbox.tracker.links["101"] == ["1"]
    assert follow_up_log(sandbox) == [("create", "101"), ("link", "101", "1"), ("label", "101", board.PROPOSED)]
    assert any("The rest is #101" in text for _, text in sandbox.tracker.comments)
    kinds = [e["kind"] for e in store.list_events("demo", "1")]
    assert kinds.count("wind_down") == 1 and "follow_up" in kinds


# What Bedrock reports for one model call with prompt caching on (measured): `inputTokens` leaves the cached
# tokens out, and `totalTokens` has them.
CACHED_CALL = {"inputTokens": 4, "cacheReadInputTokens": 14887, "cacheWriteInputTokens": 37, "outputTokens": 4}


def test_cached_tokens_count_as_input_once_and_are_also_recorded_apart():
    from agent.events import client_events, count_usage, new_usage, total_tokens

    def counted(*reports):
        usage = new_usage()
        for report in reports:
            assert list(client_events({"event": {"metadata": {"usage": report}}}, usage)) == []
        return usage

    cached = counted(CACHED_CALL)
    assert cached == {"input_tokens": 14928, "output_tokens": 4, "cache_read_tokens": 14887, "cache_write_tokens": 37}
    assert total_tokens(cached) == 14932 == sum(CACHED_CALL.values())            # each token once
    assert counted({**CACHED_CALL, "totalTokens": 14932}) == cached              # as Bedrock sends it, with its own total
    # With caching off there are no cache fields, and the counts are what they always were.
    plain = counted({"inputTokens": 1000, "outputTokens": 200}, {"inputTokens": 14900, "outputTokens": 4, "totalTokens": 14904})
    assert plain == {"input_tokens": 15900, "output_tokens": 204, "cache_read_tokens": 0, "cache_write_tokens": 0}
    assert total_tokens(plain) == 16104
    # A provider that counts cached tokens inside inputTokens says so with its total: they are not added again.
    inside = counted({"inputTokens": 14928, "outputTokens": 4, "totalTokens": 14932, "cacheReadInputTokens": 14887, "cacheWriteInputTokens": 37})
    assert inside == cached
    # The three measured calls on one growing conversation: 44,796 tokens, of which 29,811 were read from the cache.
    calls = counted({"inputTokens": 4, "cacheWriteInputTokens": 14887, "cacheReadInputTokens": 0, "outputTokens": 29, "totalTokens": 14920},
                    {"inputTokens": 4, "cacheWriteInputTokens": 37, "cacheReadInputTokens": 14887, "outputTokens": 4, "totalTokens": 14932},
                    {"inputTokens": 4, "cacheWriteInputTokens": 12, "cacheReadInputTokens": 14924, "outputTokens": 4, "totalTokens": 14944})
    assert total_tokens(calls) == 14920 + 14932 + 14944 and (calls["cache_read_tokens"], calls["cache_write_tokens"]) == (29811, 14936)
    # A count made before the cache fields existed (a stand-in reviewer, an older caller) still adds up.
    old = {"input_tokens": 50, "output_tokens": 5}
    count_usage(old, CACHED_CALL)
    assert total_tokens(old) == 14987 and old["cache_read_tokens"] == 14887


def test_a_gpt_models_tokens_are_counted_once_however_its_report_holds_the_cached_ones():
    """What Bedrock reported for calls to `us.openai.gpt-6.2-sol` and `global.openai.gpt-5.4` (measured), and what a
    provider that counts cached tokens the way OpenAI's own API does would report for the same call."""
    from agent.events import client_events, count_usage, new_usage, total_tokens

    def counted(*reports):
        usage = new_usage()
        for report in reports:
            assert list(client_events({"event": {"metadata": {"usage": report}}}, usage)) == []
        return usage

    # No cache fields at all: the two calls of one tool-using turn, as the stream reported them.
    plain = counted({"inputTokens": 80, "outputTokens": 18, "totalTokens": 98}, {"inputTokens": 120, "outputTokens": 15, "totalTokens": 135})
    assert plain == {"input_tokens": 200, "output_tokens": 33, "cache_read_tokens": 0, "cache_write_tokens": 0} and total_tokens(plain) == 233
    # Cache fields that are there and zero say the same.
    zero = counted({"inputTokens": 13, "outputTokens": 5, "totalTokens": 18, "cacheReadInputTokens": 0, "cacheWriteInputTokens": 0})
    assert zero == {"input_tokens": 13, "output_tokens": 5, "cache_read_tokens": 0, "cache_write_tokens": 0}
    # Bedrock caches a GPT model's prompt by itself, and reports it as it does for Claude: cached tokens outside
    # `inputTokens`, inside `totalTokens`. A 5,240-token prompt, written to the cache and then read from it.
    wrote = counted({"inputTokens": 2, "outputTokens": 5, "totalTokens": 5245, "cacheReadInputTokens": 0, "cacheWriteInputTokens": 5238})
    assert wrote == {"input_tokens": 5240, "output_tokens": 5, "cache_read_tokens": 0, "cache_write_tokens": 5238}
    outside = counted({"inputTokens": 282, "outputTokens": 5, "totalTokens": 5245, "cacheReadInputTokens": 4958, "cacheWriteInputTokens": 0})
    assert outside == {"input_tokens": 5240, "output_tokens": 5, "cache_read_tokens": 4958, "cache_write_tokens": 0}
    # The same call with the cached tokens inside `inputTokens`: the total is input plus output, and it counts the same.
    inside = {"inputTokens": 5240, "outputTokens": 5, "totalTokens": 5245, "cacheReadInputTokens": 4958}
    assert inside["totalTokens"] == inside["inputTokens"] + inside["outputTokens"]
    assert counted(inside) == outside and total_tokens(counted(inside)) == 5245
    assert counted({**inside, "cacheWriteInputTokens": 0}) == outside
    # Mixed over one run, every token is still counted once.
    run = counted({"inputTokens": 80, "outputTokens": 18, "totalTokens": 98}, inside,
                  {"inputTokens": 282, "outputTokens": 5, "totalTokens": 5245, "cacheReadInputTokens": 4958, "cacheWriteInputTokens": 0})
    assert total_tokens(run) == 98 + 5245 + 5245 and run["cache_read_tokens"] == 2 * 4958 and run["cache_write_tokens"] == 0
    usage = new_usage()
    count_usage(usage, {})                                        # a report with nothing in it adds nothing
    assert usage == new_usage()


def test_a_run_counts_cached_tokens_toward_its_budget_and_records_them_apart(project, monkeypatch):
    import threading
    import time

    import boto3

    from factory import config

    def run_with(max_tokens):
        store.update_project("demo", max_tokens=max_tokens)
        return factory_run.Run({"project": store.get_project("demo"), "item": {"item_id": "1"}, "lock": {"owner": "o", "fence": 1}})

    monkeypatch.setattr(ScriptedAgent, "usage", CACHED_CALL)
    run = run_with(14932)
    assert asyncio.run(run.ask(ScriptedAgent([]), "go")) == "done"                # exactly the budget: not over it
    assert run.tokens == {"input_tokens": 14928, "output_tokens": 4, "cache_read_tokens": 14887, "cache_write_tokens": 37}
    assert list(run.calls) == [14932]                                             # the size the wind-down reserve is worked out from
    tight = run_with(14931)
    with pytest.raises(factory_run.GaveUp, match="more than its budget of 14,931 tokens"):
        asyncio.run(tight.ask(ScriptedAgent([]), "go"))

    # The reviewer's tokens are added by the same rule, and a count without cache fields adds none.
    run = run_with(100_000)
    run.spend({"input_tokens": 14928, "output_tokens": 4, "cache_read_tokens": 14887, "cache_write_tokens": 37})
    run.spend({"input_tokens": 50, "output_tokens": 5})
    assert run.tokens == {"input_tokens": 14978, "output_tokens": 9, "cache_read_tokens": 14887, "cache_write_tokens": 37}

    # The live view shows the same total, the turn in progress included, and the cache counts next to it.
    s3 = boto3.client("s3", region_name=config.REGION)
    s3.create_bucket(Bucket="artifacts", CreateBucketConfiguration={"LocationConstraint": config.REGION})
    monkeypatch.setattr(config, "BUCKET_NAME", "artifacts")
    monkeypatch.setattr(factory_run, "LIVE_SECONDS", 0.01)
    run.turn_usage = {"input_tokens": 1000, "output_tokens": 200, "cache_read_tokens": 900, "cache_write_tokens": 60}
    watcher = threading.Thread(target=run.live, daemon=True)
    watcher.start()
    live, deadline = None, time.time() + 10
    while live is None and time.time() < deadline:
        try:
            live = json.loads(s3.get_object(Bucket="artifacts", Key="runs/demo/1/attempt-1/live.json")["Body"].read())
        except s3.exceptions.NoSuchKey:
            time.sleep(0.01)
    run._stop.set()
    watcher.join(5)
    assert (live["tokens"], live["budget"]) == (14987 + 1200, 100_000)
    assert (live["cache_read_tokens"], live["cache_write_tokens"]) == (14887 + 900, 37 + 60)


def test_the_reviewers_tokens_are_counted_by_the_same_rule(monkeypatch):
    from types import SimpleNamespace

    from strands.models.model import CacheConfig

    reviewers = []

    async def answer(reviewer, prompt):
        reviewers.append(reviewer)
        return SimpleNamespace(metrics=SimpleNamespace(accumulated_usage=answer.usage))

    monkeypatch.setattr(review, "invoke", answer)
    # What the library adds up over a review of two model calls, with caching on...
    answer.usage = {"inputTokens": 8, "outputTokens": 33, "totalTokens": 29852, "cacheReadInputTokens": 14887, "cacheWriteInputTokens": 14924}
    _verdict, usage = asyncio.run(review.review("us.anthropic.claude-fable-5-2", "title", "body", "diff"))
    assert usage == {"input_tokens": 29819, "output_tokens": 33, "cache_read_tokens": 14887, "cache_write_tokens": 14924}
    assert reviewers[0].model.get_config()["cache_config"] == CacheConfig(strategy="auto")
    # ...and with it off, when the counts are what they were.
    answer.usage = {"inputTokens": 29800, "outputTokens": 33, "totalTokens": 29833}
    _verdict, usage = asyncio.run(review.review("us.anthropic.claude-fable-5-2", "title", "body", "diff"))
    assert usage == {"input_tokens": 29800, "output_tokens": 33, "cache_read_tokens": 0, "cache_write_tokens": 0}


def test_a_run_that_reads_nearly_everything_from_the_cache_still_winds_down_and_still_runs_out(sandbox, monkeypatch):
    """With caching on, `inputTokens` is a handful of tokens per call. Counted alone, a run would never reach its
    budget: here each call is 1,200 tokens of which 1,000 were read from the cache and 4 were uncached input."""
    monkeypatch.setattr(ScriptedAgent, "usage", {"inputTokens": 4, "outputTokens": 186, "cacheReadInputTokens": 1000,
                                                 "cacheWriteInputTokens": 10, "totalTokens": 1200})
    item, _created = hands_on_the_rest(sandbox, monkeypatch)                     # a budget of 7,200 with 3 calls' worth kept back
    prompts = sandbox.agent.prompts
    assert [("Budget notice from the factory" in p) for p in prompts] == [False, False, False, True, False]
    assert "3,765 of its 7,200 tokens" in prompts[3]
    assert item["status"] == store.IN_REVIEW and item["follow_up"] == "101"
    # 5 model calls and the stand-in reviewer's 55 tokens for each of 4 reviews: one beside each of the three gate
    # runs that failed, and the one of the code that passed. Each token is in the total once.
    assert item["tokens"] == {"input_tokens": 5 * 1014 + 4 * 50, "output_tokens": 5 * 186 + 4 * 5, "cache_read_tokens": 5000, "cache_write_tokens": 50}
    # The month's record has the same counts.
    assert store.get_usage("demo") == {"month": store.get_usage("demo")["month"], "runs": 1, **item["tokens"]}

    # Without a wind-down, the same calls end the attempt once they pass the budget.
    sandbox.tracker.add(2, "add() is slow", "Make it faster.")
    store.update_project("demo", max_tokens=3000, wind_down_turns=0)
    failed = sandbox.start([lambda: sandbox.write(WRONG), lambda: "still looking", lambda: "nearly there", lambda: "never asked"], item_id="2")
    assert failed["status"] == store.FAILED and "more than its budget of 3,000 tokens" in failed["error"]
    assert len(sandbox.agent.prompts) == 3 and failed["tokens"]["cache_read_tokens"] == 3000
    assert store.get_usage("demo")["runs"] == 2 and store.get_usage("demo")["cache_read_tokens"] == 8000


def test_a_follow_up_starts_by_itself_when_plans_do_and_a_run_with_budget_is_never_told(sandbox):
    store.update_project("demo", max_tokens=7200, wind_down_turns=3, auto_approve_plans=True)
    item = sandbox.start([lambda: sandbox.write(RIGHT), lambda: "Fixed."])
    assert item["status"] == store.IN_REVIEW and "follow_up" not in item and list(sandbox.tracker.issues) == ["1"]
    assert not any("Budget notice" in p for p in sandbox.agent.prompts)

    run = factory_run.Run({"project": store.get_project("demo"), "item": {"item_id": "1"}, "lock": {"owner": "o", "fence": 1}})
    run.save = lambda **attrs: None
    ref = factory_run._file_follow_up(run, {"title": "The rest", "description": "what is left", "kind": "task"}, sandbox.tracker)
    assert ref == "#101" and sandbox.tracker.issues["101"].labels == ["factory"]
    body = sandbox.tracker.issues["101"].body          # ends with where it came from; the run's follow-up.md has the same text
    assert body == ("what is left\n\n---\nFollow-up to #1: the agent working that issue ran low on its token budget, landed "
                    "the part that works, and left this.") and run.artifacts["follow-up.md"] == f"# The rest\n\n{body}"
    assert follow_up_log(sandbox) == [("create", "101"), ("link", "101", "1"), ("label", "101", "factory")]
    said = [e["message"] for e in store.list_events("demo", "1") if e["kind"] == "follow_up"]
    assert len(said) == 1 and "#101 (a task), linked in the tracker to wait for #1; it starts once this is merged" in said[0]


def hands_on_the_rest(sandbox, monkeypatch, creates=True):
    """A run that is told its budget is low after its third model call, lands a fix and hands the rest on.
    Returns the item and the labels each issue was created with."""
    store.update_project("demo", max_tokens=7200, wind_down_turns=3, auto_approve_plans=True)
    created, create = [], sandbox.tracker.create_issue

    def create_issue(title, body, labels, parent_id=None):
        if not creates:
            raise RuntimeError("403 Forbidden: issues are disabled")
        created.append(list(labels))
        return create(title, body, labels, parent_id=parent_id)

    monkeypatch.setattr(sandbox.tracker, "create_issue", create_issue)

    def hand_on():
        sandbox.write(RIGHT)
        return factory_tools.file_follow_up(
            "The rest", "The pull request fixes add() for two numbers. Still to do: accept any number of arguments "
                        "in calc.py, with tests for none, one and many.")

    item = sandbox.start([lambda: sandbox.write(WRONG), lambda: "still looking", lambda: "nearly there", hand_on,
                          lambda: "Covers the two-number case only."])
    return item, created


def follow_up_log(sandbox):
    """What the factory did to the follow-up issue in the tracker, in order."""
    return [entry for entry in sandbox.tracker.log if entry[1] == "101"]


def test_a_follow_up_that_cannot_be_linked_stays_filed_and_is_not_handed_over(sandbox, monkeypatch):
    sandbox.tracker.link_errors["1"] = "the token may not set dependencies"
    item, created = hands_on_the_rest(sandbox, monkeypatch)

    # The issue exists and the pull request names it, but nothing hands it to an agent.
    assert item["status"] == store.IN_REVIEW and item["pr_number"] == 7 and item["follow_up"] == "101"
    assert created == [[]] and sandbox.tracker.issues["101"].labels == []
    assert follow_up_log(sandbox) == [("create", "101")] and "101" not in sandbox.tracker.links
    assert any("The rest is #101" in text for _, text in sandbox.tracker.comments)
    events = store.list_events("demo", "1")
    kinds = [e["kind"] for e in events]
    assert "follow_up" not in kinds and "follow_up_failed" not in kinds
    [told] = [e for e in events if e["kind"] == "follow_up_unlinked"]
    assert "#101" in told["message"] and "wait for #1 (the token may not set dependencies)" in told["message"]
    assert "`factory` label" in told["message"] and told["data"]["follow_up"] == "101"
    assert not any("starts once this is merged" in e["message"] for e in events)


def test_a_follow_up_on_a_tracker_without_dependency_links_is_not_handed_over(sandbox, monkeypatch):
    sandbox.tracker.can_depend = False
    item, created = hands_on_the_rest(sandbox, monkeypatch)
    assert item["follow_up"] == "101" and created == [[]] and sandbox.tracker.issues["101"].labels == []
    [told] = [e for e in store.list_events("demo", "1") if e["kind"] == "follow_up_unlinked"]
    assert "wait for #1 (fake doesn't support dependencies)" in told["message"]


def test_a_follow_up_whose_label_is_refused_is_linked_and_says_it_was_not_handed_over(sandbox, monkeypatch):
    def add_label(issue_id, label):
        raise RuntimeError("422: no such label")

    monkeypatch.setattr(sandbox.tracker, "add_label", add_label)
    item, _created = hands_on_the_rest(sandbox, monkeypatch)
    assert item["follow_up"] == "101" and sandbox.tracker.links["101"] == ["1"] and sandbox.tracker.issues["101"].labels == []
    events = store.list_events("demo", "1")
    [told] = [e for e in events if e["kind"] == "follow_up_unlabelled"]
    assert "linked in the tracker to wait for #1" in told["message"] and "RuntimeError: 422: no such label" in told["message"]
    assert not any("starts once this is merged" in e["message"] for e in events)


def test_a_tracker_that_refuses_the_follow_up_issue_does_not_stop_the_pull_request(sandbox, monkeypatch):
    item, created = hands_on_the_rest(sandbox, monkeypatch, creates=False)
    assert item["status"] == store.IN_REVIEW and item["pr_number"] == 7 and "follow_up" not in item
    assert created == [] and list(sandbox.tracker.issues) == ["1"] and follow_up_log(sandbox) == []
    assert "**This covers part of the issue.**" in sandbox.opened[0]["body"]
    events = store.list_events("demo", "1")
    [told] = [e for e in events if e["kind"] == "follow_up_failed"]
    assert "couldn't be filed (RuntimeError: 403 Forbidden: issues are disabled)" in told["message"]
    assert "follow-up.md" in told["message"] and not any(e["kind"] == "follow_up" for e in events)
    assert not any("The rest is" in text for _, text in sandbox.tracker.comments)


def test_a_retry_continues_from_the_work_a_failed_attempt_left(sandbox, monkeypatch):
    import shutil

    import boto3

    from urllib.parse import unquote, urlparse

    from factory import config
    s3 = boto3.client("s3", region_name=config.REGION)
    s3.create_bucket(Bucket="artifacts", CreateBucketConfiguration={"LocationConstraint": config.REGION})
    monkeypatch.setattr(config, "BUCKET_NAME", "artifacts")
    # The sandbox can't read the bucket: it gets signed links from the dispatcher. Follow them here.
    fetched = []

    def download(url):
        path = unquote(urlparse(url).path)
        assert "X-Amz-Signature" in url
        fetched.append(path[path.index("runs/"):])
        return s3.get_object(Bucket="artifacts", Key=fetched[-1])["Body"].read().decode()

    monkeypatch.setattr(factory_run, "_download", download)
    store.update_project("demo", max_fix_iterations=1)

    def half_done():
        sandbox.write(WRONG, "start on add")                           # committed, and wrong
        (sandbox.work / "helpers.py").write_text("def double(n):\n    return n * 2\n")      # new, never committed
        factory_tools.save_progress("helpers.py is done. add() still subtracts: fix the operator in calc.py.")

    failed = sandbox.start([half_done, lambda: "can't see it"])
    assert failed["status"] == store.FAILED and failed["resume_attempt"] == 1 and sandbox.branches() == ["main"]
    assert "The unfinished work was kept" in sandbox.tracker.comments[-1][1]
    payload = dispatch.agent_payload(store.get_project("demo"), failed | {"lock_owner": "x"}, 0)
    assert payload["item"]["resume_reason"].startswith("checks were still failing") and payload["resume"]["attempt"] == 1
    assert dispatch.resume_links(store.get_project("demo"), {"item_id": "1"}) is None           # nothing to continue from

    # A fresh sandbox: nothing of the first attempt is on disk or on GitHub.
    shutil.rmtree(sandbox.work)
    monkeypatch.setattr(factory_run, "repo_ready", False)
    assert sync.requeue(store.get_project("demo"), "1", "retry")
    seen = {}

    def finish():
        seen["log"] = _git(sandbox.work, "log", "--format=%s", "origin/main..HEAD").split("\n")[0]
        seen["helpers"] = (sandbox.work / "helpers.py").read_text()
        assert (sandbox.work / "calc.py").read_text() == WRONG
        sandbox.write(RIGHT)

    item = sandbox.start([finish, lambda: "Fixed add()."])
    task = sandbox.agent.prompts[0]
    assert "You are continuing this issue, not starting it" in task and "checks were still failing" in task
    assert "add() still subtracts: fix the operator in calc.py." in task
    # What it is told about the checks is about the base branch, not the carried-over commit, which stays unverified.
    assert "None of it was verified" in task and "as you found it" not in task and "no need to run them" not in task
    assert ("Every check listed passed on origin/main, before any change and before the carried-over work was applied. "
            "That says nothing about the carried-over work, which is still unverified.") in task
    assert fetched == ["runs/demo/1/attempt-1/resume.patch", "runs/demo/1/attempt-1/progress.md"]
    assert seen == {"log": factory_run.CARRIED_OVER, "helpers": "def double(n):\n    return n * 2\n"}
    assert item["status"] == store.IN_REVIEW and not item.get("resume_attempt")
    assert "double" in _git(sandbox.remote, "show", f"{item['branch']}:helpers.py")
    events = store.list_events("demo", "1")
    assert "resumed" in [e["kind"] for e in events]
    # The baseline was taken on the base branch, before the earlier work went in: the test that work
    # broke is this run's to fix, not something that "was already failing".
    assert [e["message"] for e in events if e["kind"] == "baseline"][-1].endswith("already failing: none")

    # Stopping an item isn't asking for its work back: the pointer goes with it.
    store.upsert_item("demo", "9", {"title": "t", "resume_attempt": 1})
    store.claim_item("demo", "9", "session-9")
    sync.stop(store.get_project("demo"), "9", "stopped")
    assert not store.get_item("demo", "9").get("resume_attempt")


# ---- the gate reuses a passing run_checks on the same files (issue 128) ----

REUSED = "results from the agent's run_checks on the same files, not run again"
IN_THE_PR = "These results are from the agent's own `run_checks`"
TWICE = ["compile", "test", "compile", "test"]            # once by the agent's run_checks, once by the gate


def _work(counted, *turns, item_id="1"):
    """Work an item with these agent turns. Returns (the item, the checks that ran from the agent's first turn on:
    by its run_checks and by the gate)."""
    def begin():
        del counted.ran[:]
        return turns[0]()

    return counted.start([begin, *turns[1:]], item_id=item_id), counted.ran


def _checks(item_id="1"):
    """The item's `checks` events, in the order of the fix rounds they closed."""
    return sorted((e for e in store.list_events("demo", item_id) if e["kind"] == "checks"), key=lambda e: e["data"]["round"])


def test_the_fingerprint_names_the_files_that_would_be_published_and_leaves_the_index_alone(tmp_path, monkeypatch):
    repo = tmp_path / "workspace"
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "calc.py").write_text(RIGHT)
    (repo / ".gitignore").write_text("__pycache__/\n")
    for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        _git(repo, *args)
    monkeypatch.setattr(workspace, "WORKSPACE_ROOT", repo)
    committed = workspace.fingerprint()
    assert committed and workspace.fingerprint() == committed

    (repo / "calc.py").write_text(WRONG)                                   # an edit, uncommitted...
    edited = workspace.fingerprint()
    assert edited != committed
    assert _git(repo, "status", "--porcelain") == " M calc.py\n"           # ...which it did not stage in the agent's index
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "edit")
    assert workspace.fingerprint() == edited                               # committing it changes nothing

    (repo / "notes.txt").write_text("new\n")                               # a new file git doesn't ignore
    assert workspace.fingerprint() != edited
    # A check that lists its files with git sees the file only once it is tracked: that is a change too,
    # though no content changed. Committing what is already tracked is not.
    untracked = workspace.fingerprint()
    _git(repo, "add", "notes.txt")
    tracked = workspace.fingerprint()
    assert tracked not in (untracked, edited)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "notes")
    assert workspace.fingerprint() == tracked
    _git(repo, "rm", "-q", "--cached", "notes.txt")                        # and back: on disk, no longer tracked
    assert workspace.fingerprint() == untracked
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "no notes")
    (repo / "notes.txt").unlink()
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__" / "calc.pyc").write_text("a cache the tests rewrite")
    assert workspace.fingerprint() == edited                               # one it does ignore
    (repo / "calc.py").chmod(0o755)
    assert workspace.fingerprint() != edited                               # what git records of a file's mode

    # An edit that keeps a file's size, made in the same second as the agent's `git add`, and looked at later:
    # only the index's own age tells git to read the file instead of trusting its size and time.
    while time.time() % 1 > 0.05:
        time.sleep(0.005)
    (repo / "calc.py").write_text(RIGHT)
    _git(repo, "add", "calc.py")
    with open(repo / "calc.py", "r+") as same_file:
        same_file.write(WRONG)
    time.sleep(1.1)
    assert _git(repo, "cat-file", "-p", f"{workspace._worktree_tree(repo)}:calc.py") == WRONG

    related = tmp_path / "related" / "api"                                 # a related repository counts the same way
    _git(tmp_path, "clone", "-q", str(repo), str(related))
    beside = workspace.fingerprint()
    (related / "calc.py").write_text(RIGHT)
    assert workspace.fingerprint() != beside
    monkeypatch.setattr(workspace, "WORKSPACE_ROOT", tmp_path / "nowhere")
    assert workspace.fingerprint() is None                                 # it can't be computed: equal to nothing


def test_a_passing_run_checks_on_the_same_files_is_not_run_again_at_the_gate(counted):
    def fix():
        counted.write(RIGHT)
        assert "Nothing you're responsible for is failing." in factory_tools.run_checks()

    item, ran = _work(counted, fix, lambda: "Fixed add().")
    assert ran == ["compile", "test"]                                       # the agent's run_checks; the gate ran nothing
    assert item["status"] == store.IN_REVIEW and item["pr_number"] == 7
    (event,) = _checks()
    assert event["message"] == f"all checks passed; {REUSED}"
    assert event["data"]["reused"]["source"] == "run_checks" and [c["passed"] for c in event["data"]["checks"]] == [True, True]
    # The pull request says where the results are from; the review of the diff came after, as it always did.
    body = counted.opened[0]["body"]
    assert IN_THE_PR in body and body.count("| passed |") == 2 and "approve - looks right" in body
    assert "**Verification** (run by the factory in the sandbox before this left it)" in body
    phases = [e["message"] for e in store.list_events("demo", "1") if e["kind"] == "phase"]
    assert "the agent's run_checks passed on these same files: using its results" in phases
    assert "independent review of the diff" in phases and not any("running compiler" in p for p in phases)


def test_committing_after_run_checks_changes_nothing_and_what_is_uncommitted_still_goes_back(counted):
    def fix_without_committing():
        (counted.work / "calc.py").write_text(RIGHT)
        factory_tools.run_checks()

    def commit():
        _git(counted.work, "commit", "-qam", "fix add")

    item, ran = _work(counted, fix_without_committing, commit, lambda: "Fixed add().")
    assert ran == ["compile", "test"]                                       # neither gate run ran a check
    first, second = _checks()
    assert first["message"] == f"failing: uncommitted changes; {REUSED}" and second["message"] == f"all checks passed; {REUSED}"
    assert "## uncommitted changes" in counted.agent.prompts[1] and "calc.py" in counted.agent.prompts[1]
    assert item["status"] == store.IN_REVIEW and IN_THE_PR in counted.opened[0]["body"]


@pytest.mark.parametrize("change", ["a tracked file", "a new file", "a new file, uncommitted"])
def test_any_change_to_the_files_after_run_checks_runs_every_check_at_the_gate(counted, change):
    def fix():
        counted.write(WRONG)
        factory_tools.run_checks()                                          # it fails: the agent goes on working
        counted.write(RIGHT)
        factory_tools.run_checks()
        if change == "a tracked file":
            counted.write(RIGHT + "# tidied\n", "tidy")
        else:
            (counted.work / "notes.txt").write_text("notes\n")
            if change == "a new file":
                _git(counted.work, "add", "notes.txt")
                _git(counted.work, "commit", "-qm", "notes")

    def commit():
        _git(counted.work, "add", "notes.txt")
        _git(counted.work, "commit", "-qm", "notes")

    turns = [fix, commit, lambda: "Fixed add()."] if "uncommitted" in change else [fix, lambda: "Fixed add()."]
    item, ran = _work(counted, *turns)
    # Two calls of run_checks, then the gate ran both checks itself (twice when it had to send the new file back).
    assert ran == TWICE + ["compile", "test"] * (len(turns) - 1)
    assert not any("run_checks" in e["message"] or e["data"].get("reused") for e in _checks())
    assert item["status"] == store.IN_REVIEW and IN_THE_PR not in counted.opened[0]["body"]


def test_a_file_untracked_during_run_checks_and_committed_unchanged_is_checked_at_the_gate(counted):
    # The detected Python compile check (agent/checks.py) lists its files with git, so it never looks at a file
    # that isn't tracked yet. Committing that file changes no content, and still the gate must not reuse the pass.
    seed = counted.work.parent / "seed"
    compile_tracked = f"git ls-files -z '*.py' | xargs -0 -r {sys.executable} -m py_compile"
    (seed / ".cloudagent" / "factory.json").write_text(json.dumps({"checks": [
        {"name": "compile", "command": compile_tracked}, {"name": "test", "command": f"{sys.executable} test_calc.py"}]}))
    for args in (["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "compile what git tracks"],
                 ["push", "-q", str(counted.remote), "main"]):
        _git(seed, *args)

    def add_a_file():
        counted.write(RIGHT)
        (counted.work / "helpers.py").write_text("def double(n:\n")         # doesn't compile, and isn't tracked
        assert "Nothing you're responsible for is failing." in factory_tools.run_checks()
        _git(counted.work, "add", "-A")
        _git(counted.work, "commit", "-qm", "helpers")                      # unchanged since run_checks

    def repair():
        (counted.work / "helpers.py").write_text("def double(n):\n    return n * 2\n")
        _git(counted.work, "commit", "-qam", "helpers compile")

    item, ran = _work(counted, add_a_file, repair, lambda: "Fixed add().")
    assert ran == TWICE + ["compile", "test"]                               # run_checks, then the gate in both rounds
    assert "## compile failed" in counted.agent.prompts[1] and "helpers.py" in counted.agent.prompts[1]
    assert [e["message"] for e in _checks()] == ["failing: compile", "all checks passed"]
    assert not any(e["data"].get("reused") for e in _checks())
    assert item["status"] == store.IN_REVIEW and IN_THE_PR not in counted.opened[0]["body"]


def test_files_git_ignores_do_not_count_as_a_change(counted):
    def fix():
        counted.write(RIGHT)
        factory_tools.run_checks()
        (counted.work / "__pycache__").mkdir(exist_ok=True)
        (counted.work / "__pycache__" / "calc.cpython-0.pyc").write_text("what a test run leaves behind")

    item, ran = _work(counted, fix, lambda: "Fixed add().")
    assert ran == ["compile", "test"] and _checks()[0]["message"] == f"all checks passed; {REUSED}"
    assert item["status"] == store.IN_REVIEW


def test_a_failing_run_checks_is_run_again_even_on_the_same_files(counted):
    seen = {}

    def wrong():
        counted.write(WRONG)
        assert "## test failed" in factory_tools.run_checks()

    def right():
        seen["first gate"] = list(counted.ran)
        counted.write(RIGHT)

    item, ran = _work(counted, wrong, right, lambda: "Fixed add().")
    assert seen["first gate"] == TWICE and ran == TWICE + ["compile", "test"]   # a failure is never taken on trust
    assert "## test failed" in counted.agent.prompts[1]
    assert [e["message"] for e in _checks()] == ["failing: test", "all checks passed"] and item["status"] == store.IN_REVIEW


def test_a_check_that_was_already_failing_is_reused_and_still_marked_in_the_pull_request(counted):
    seed = counted.work.parent / "seed"
    (seed / "test_calc.py").write_text("raise SystemExit('main is broken')\n")
    for args in (["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "break the test"], ["push", "-q", str(counted.remote), "main"]):
        _git(seed, *args)

    def fix():
        counted.write(RIGHT)
        assert "Nothing you're responsible for is failing." in factory_tools.run_checks()

    item, ran = _work(counted, fix, lambda: "Fixed add().")
    assert ran == ["compile", "test"] and item["status"] == store.IN_REVIEW
    (event,) = _checks()
    assert event["message"] == f"passed, except test: already failing before the change, so not held against it; {REUSED}"
    assert [c["already_failing"] for c in event["data"]["checks"]] == [False, True]
    body = counted.opened[0]["body"]
    assert "| failing before this change (not caused by it) |" in body and "| passed |" in body and IN_THE_PR in body


def test_nothing_is_recorded_when_a_file_changes_while_run_checks_is_running(counted, monkeypatch):
    from agent import checks

    def fix():
        counted.write(RIGHT)
        factory_tools.run_checks()
        assert factory_tools.last_checks                                    # a record that the next call must not leave standing
        run = checks.run

        def edited_meanwhile(command, cwd, timeout, name=""):
            (counted.work / "calc.py").write_text(RIGHT + "# written by another tool call\n")
            return run(command, cwd, timeout, name)

        monkeypatch.setattr(checks, "run", edited_meanwhile)
        factory_tools.run_checks()
        monkeypatch.setattr(checks, "run", run)
        assert factory_tools.last_checks is None
        (counted.work / "calc.py").write_text(RIGHT)                        # back to what the first call ran on

    item, ran = _work(counted, fix, lambda: "Fixed add().")
    assert ran == TWICE + ["compile", "test"] and _checks()[0]["message"] == "all checks passed"
    assert item["status"] == store.IN_REVIEW and IN_THE_PR not in counted.opened[0]["body"]


@pytest.mark.parametrize("touched_after", [False, True])
def test_a_related_repository_changed_after_run_checks_runs_every_check_at_the_gate(counted, tmp_path, touched_after):
    from agent.tools import files
    api, docs = _related_remote(tmp_path), _related_remote(tmp_path, "docs")
    store.update_project("demo", related_repos=[{"url": str(api), "writable": True}, {"url": str(docs)}])

    def route(path):
        files.write_file("../related/api/routes.py", f"ADD_ROUTE = '{path}'\n")
        _git(tmp_path / "related" / "api", "commit", "-qam", f"Route {path}")

    def fix():
        counted.write(RIGHT)
        route("/sum")
        factory_tools.run_checks()
        if touched_after:
            route("/total")

    item, ran = _work(counted, fix, lambda: "Fixed add().")
    assert ran == (TWICE if touched_after else ["compile", "test"])        # the read-only one beside it is no obstacle
    assert _checks()[0]["message"] == ("all checks passed" if touched_after else f"all checks passed; {REUSED}")
    assert item["status"] == store.IN_REVIEW and (IN_THE_PR in counted.opened[-1]["body"]) is not touched_after


def test_a_record_is_never_used_by_the_next_run_nor_after_an_edit_in_a_fix_round(counted, tmp_path, monkeypatch):
    seen = {}

    def fix_without_committing():
        (counted.work / "calc.py").write_text(RIGHT)
        factory_tools.run_checks()

    def edit_and_commit():
        seen["first gate"] = list(counted.ran)
        counted.write(RIGHT + "# tidied\n")

    def back():
        counted.write(RIGHT)
        factory_tools.run_checks()

    # The first gate run reuses what run_checks found and sends the uncommitted file back. The fix round edits
    # it: the record is of other files now. The reviewer then asks for a change, which gets the record this ends on.
    verdicts = [{"verdict": "request_changes", "summary": "untidy", "findings": [{"severity": "blocking", "comment": "drop the comment"}]},
                *[{"verdict": "approve", "summary": "good", "findings": []}] * 2]         # the second is for the next run

    async def reviewer(*_args):
        return verdicts.pop(0), {}

    monkeypatch.setattr(review, "review", reviewer)
    item, ran = _work(counted, fix_without_committing, edit_and_commit, back, lambda: "Fixed add().")
    assert seen["first gate"] == ["compile", "test"] and ran == TWICE + ["compile", "test"]
    assert item["status"] == store.IN_REVIEW and IN_THE_PR in counted.opened[0]["body"]
    left = factory_tools.last_checks
    assert left and len(verdicts) == 1

    # The next run in this process ends on the very same files (a fresh clone, the same fix) without calling
    # run_checks. What the first run left would match in every way, and is gone before the agent starts.
    monkeypatch.setattr(workspace, "WORKSPACE_ROOT", tmp_path / "workspace-2")
    monkeypatch.setattr(factory_run, "repo_ready", False)
    counted.tracker.add(2, "add() again", "The same fix.")

    def same_fix():
        seen["record"] = factory_tools.last_checks
        (tmp_path / "workspace-2" / "calc.py").write_text(RIGHT)
        _git(tmp_path / "workspace-2", "commit", "-qam", "fix add")
        seen["same files"] = workspace.fingerprint() == left["fingerprint"]

    second, ran = _work(counted, same_fix, lambda: "Fixed add().", item_id="2")
    assert seen["record"] is None and seen["same files"] is True
    assert ran == ["compile", "test"] and _checks("2")[0]["message"] == "all checks passed"
    assert second["status"] == store.IN_REVIEW and IN_THE_PR not in counted.opened[-1]["body"]


# ---- the reviewer reads the diff while the gate's checks run (issue 128) ----

BLOCKING = {"verdict": "request_changes", "summary": "misses negatives",
            "findings": [{"severity": "blocking", "file": "calc.py", "line": 2, "comment": "add a test for negative numbers"}]}
APPROVE = {"verdict": "approve", "summary": "good", "findings": []}


def _reviews(monkeypatch, *verdicts):
    """Stand in for the reviewer: each review gives the next of `verdicts` (an exception is raised) and costs
    55 tokens. Returns the diffs that were reviewed, in order."""
    left, read = list(verdicts), []

    async def reviewer(_model, _title, _body, diff):
        read.append(diff)
        verdict = left.pop(0)
        if isinstance(verdict, Exception):
            raise verdict
        return verdict, {"input_tokens": 50, "output_tokens": 5}

    monkeypatch.setattr(review, "review", reviewer)
    return read


def _events(kind, item_id="1"):
    return [e for e in store.list_events("demo", item_id) if e["kind"] == kind]


def test_the_reviewer_starts_reading_while_the_gates_checks_are_still_running(sandbox, monkeypatch):
    import threading

    from agent import checks

    order, reading, at_the_gate, run = [], threading.Event(), [], checks.run

    def check(command, cwd, timeout, name=""):
        result = run(command, cwd, timeout, name)
        if at_the_gate:
            reading.wait(5)             # a review that waits for the checks would leave this to time out
            order.append(f"{name} finished")
        return result

    async def reviewer(*_args):
        order.append("review started")
        reading.set()
        return APPROVE, {}

    monkeypatch.setattr(checks, "run", check)
    monkeypatch.setattr(review, "review", reviewer)
    item = sandbox.start([lambda: at_the_gate.append(True) or sandbox.write(RIGHT), lambda: "Fixed add()."])
    assert order == ["review started", "compile finished", "test finished"]
    assert item["status"] == store.IN_REVIEW and "**Automated review:** approve - good" in sandbox.opened[0]["body"]
    assert "running compiler, linter and tests; a reviewer is reading the diff at the same time" in [e["message"] for e in _events("phase")]


def test_a_review_that_outlasts_passing_checks_shows_as_reviewing_and_no_phase_is_new(sandbox, monkeypatch):
    phases, phase, reviews = [], factory_run.Run.phase, []
    monkeypatch.setattr(factory_run.Run, "phase", lambda self, name, message="": phases.append((name, message)) or phase(self, name, message))

    async def reviewer(*_args):
        reviews.append(phases[-1][0])
        for _ in range(500 if len(reviews) == 2 else 0):    # the second: not done until the run is waiting for it alone
            if phases[-1][0] != "verifying":
                break
            await asyncio.sleep(0.01)
        return APPROVE, {}

    monkeypatch.setattr(review, "review", reviewer)
    item = sandbox.start([lambda: sandbox.write(WRONG), lambda: sandbox.write(RIGHT), lambda: "Fixed add()."])
    assert item["status"] == store.IN_REVIEW and reviews == ["verifying", "verifying"]        # both began beside the checks
    assert [name for name, _ in phases] == ["setup", "context", "coding", "verifying", "fixing", "verifying", "reviewing", "publishing"]
    assert dict(phases)["reviewing"] == "the checks passed; the review that started with them is still reading the diff"


def test_failing_checks_and_review_findings_go_back_together_and_the_fixed_code_is_reviewed_again(sandbox, monkeypatch):
    store.update_project("demo", max_review_rounds=1)
    read = _reviews(monkeypatch, BLOCKING, APPROVE)
    item = sandbox.start([lambda: sandbox.write(WRONG), lambda: sandbox.write(RIGHT), lambda: "Fixed add()."])
    _task, fix, _describe = sandbox.agent.prompts                           # one message, one fix round
    assert "fix round 1 of 5" in fix and "## test failed" in fix and "add(2, 3) should be 5" in fix
    assert "## review findings" in fix and "[blocking] calc.py:2: add a test for negative numbers" in fix
    # The review beside the failing checks did not use up the run's one review round: the code that is published was reviewed.
    assert len(read) == 2 and "+    return a - b" in read[0] and "+    return a + b" in read[1]
    body = sandbox.opened[0]["body"]
    assert item["status"] == store.IN_REVIEW and "needed 1 fix round(s)" in body
    assert "**Automated review:** approve - good" in body and "misses negatives" not in body
    uncounted = [e for e in _events("review") if e["data"].get("counted") is False]
    assert len(_events("review")) == 2 and len(uncounted) == 1 and uncounted[0]["message"].startswith("request_changes: misses negatives (")
    # Three turns of the agent and both reviews, counted as a review round or not.
    assert (item["tokens"]["input_tokens"], item["tokens"]["output_tokens"]) == (3 * 1000 + 2 * 50, 3 * 200 + 2 * 5)


@pytest.mark.parametrize("beside", [APPROVE, RuntimeError("the model is throttled")])
def test_failing_checks_go_back_alone_when_the_review_beside_them_approves_or_does_not_finish(sandbox, monkeypatch, beside):
    read = _reviews(monkeypatch, beside, APPROVE)
    item = sandbox.start([lambda: sandbox.write(WRONG), lambda: sandbox.write(RIGHT), lambda: "Fixed add()."])
    _task, fix, _describe = sandbox.agent.prompts
    assert "fix round 1 of 5" in fix and "## test failed" in fix and "## review findings" not in fix and "reviewer" not in fix
    assert item["status"] == store.IN_REVIEW and len(read) == 2 and "**Automated review:** approve - good" in sandbox.opened[0]["body"]
    broke = isinstance(beside, Exception)
    assert [e["message"] for e in _events("review_failed")] == (
        ["the review beside the failing checks didn't finish (RuntimeError: the model is throttled); "
         "the failures go back to the agent without it"] if broke else [])
    assert item["tokens"]["input_tokens"] == 3 * 1000 + (1 if broke else 2) * 50


@pytest.mark.parametrize("where", ["here", "in a related repository"])
def test_no_review_is_started_in_a_round_that_has_uncommitted_files(sandbox, tmp_path, monkeypatch, where):
    from agent.tools import files
    store.update_project("demo", related_repos=[{"url": str(_related_remote(tmp_path)), "writable": True}])
    read, seen = _reviews(monkeypatch, APPROVE), {}

    def forgot_to_commit():
        if where == "here":
            (sandbox.work / "calc.py").write_text(RIGHT)
        else:
            sandbox.write(RIGHT)
            files.write_file("../related/api/routes.py", "ADD_ROUTE = '/sum'\n")

    def commit():
        seen["reviews by then"] = len(read)
        _git(sandbox.work if where == "here" else tmp_path / "related" / "api", "commit", "-qam", "commit it")

    item = sandbox.start([forgot_to_commit, commit, lambda: "Fixed add()."])
    assert "## uncommitted changes" in sandbox.agent.prompts[1] and seen == {"reviews by then": 0}
    assert len(read) == 1 and item["status"] == store.IN_REVIEW             # the committed diff was reviewed, once


def test_no_review_is_ever_started_with_review_turned_off(sandbox, monkeypatch):
    store.update_project("demo", review=False)
    read = _reviews(monkeypatch)
    item = sandbox.start([lambda: sandbox.write(WRONG), lambda: sandbox.write(RIGHT), lambda: "Fixed add()."])
    assert read == [] and _events("review") == [] and item["status"] == store.IN_REVIEW
    assert "Automated review" not in sandbox.opened[-1]["body"] and item["tokens"]["input_tokens"] == 3 * 1000
    assert [e["message"] for e in _events("phase")].count("running compiler, linter and tests") == 2


# ---- the reviewer, the planner and the budget on a GPT model ----
#
# The real agent library with Bedrock's answers scripted, as in
# `test_three_prompts_through_the_agent_library_keep_the_issue_and_count_every_call_once`. Nothing leaves the process.

GPT, CLAUDE = "us.openai.gpt-6.2-sol", "us.anthropic.claude-fable-5-2"
# What a model call reports when nothing was cached: no cache fields at all, as the streamed reports of the short
# turns measured on `us.openai.gpt-6.2-sol` had none.
PLAIN_CALL = {"inputTokens": 1000, "outputTokens": 200, "totalTokens": 1200}
# A reasoning block `us.openai.gpt-6.2-sol` returned unasked (measured, in a planning turn): only `redactedContent`.
KEPT_TO_ITSELF = b"rsn_eyJhbGciOiJFUzI1NiIsInR5cCI6ImFyY2grandzIiwicHJvZmlsZSI6ImFyY2gtMSJ9"
REVIEW = review.review          # the reviewer itself: the `sandbox` fixture puts a stand-in in its place


def _says(*blocks, stop=None, usage=PLAIN_CALL):
    """One model response as Bedrock streams it. A block is text, a tool call `(name, input)` (an input given as
    text is sent as it is, for one that was cut off), or the bytes of a reasoning block the model keeps to itself.
    It stops as such a response does unless `stop` says otherwise."""
    events = [{"messageStart": {"role": "assistant"}}]
    for index, block in enumerate(blocks):
        if isinstance(block, str):
            events.append({"contentBlockDelta": {"delta": {"text": block}, "contentBlockIndex": index}})
        elif isinstance(block, bytes):
            events.append({"contentBlockDelta": {"delta": {"reasoningContent": {"redactedContent": block}}, "contentBlockIndex": index}})
        else:
            name, tool_input = block
            _says.calls += 1
            events += [{"contentBlockStart": {"start": {"toolUse": {"toolUseId": f"call-{_says.calls}", "name": name}}, "contentBlockIndex": index}},
                       {"contentBlockDelta": {"delta": {"toolUse": {"input": tool_input if isinstance(tool_input, str) else json.dumps(tool_input)}},
                                              "contentBlockIndex": index}}]
        events.append({"contentBlockStop": {"contentBlockIndex": index}})
    stop = stop or ("tool_use" if any(isinstance(block, tuple) for block in blocks) else "end_turn")
    return {"stream": iter([*events, {"messageStop": {"stopReason": stop}}, {"metadata": {"usage": dict(usage), "metrics": {"latencyMs": 1}}}])}


_says.calls = 0


def _read(request):
    """What a request gives the model to read last: the text of its newest message, tool results included."""
    parts = []
    for block in request["messages"][-1]["content"]:
        parts += [block["text"]] if "text" in block else [c.get("text", "") for c in block.get("toolResult", {}).get("content", [])]
    return "\n".join(parts)


def _script(**agents):
    """An answer for `bedrock`: each agent of a run, told apart by its system prompt, says the next of its scripted
    responses (the blocks of each, see `_says`)."""
    left = {name: list(responses) for name, responses in agents.items()}
    prompts = {factory_run.CODING_PROMPT: "worker", factory_run.PLANNING_PROMPT: "planner", review.REVIEW_PROMPT: "reviewer"}

    def answer(request):
        return _says(*left[prompts[request["system"][0]["text"]]].pop(0))

    return answer


@pytest.fixture
def bedrock(monkeypatch):
    """Every model the code under test builds is the real one, answering from a script instead of from Bedrock:
    `bedrock.answer` is given each request and returns the response (`_says`). `bedrock.requests` holds every
    request as it would have been sent, `bedrock.models` every model that was built."""
    from types import SimpleNamespace

    from agent import coding_agent

    build, box = coding_agent.bedrock_model, SimpleNamespace(requests=[], models=[], answer=None)

    def converse_stream(**request):
        box.requests.append(request)
        return box.answer(request)

    def scripted(*args, **kwargs):
        model = build(*args, **kwargs)
        model.client.converse_stream = converse_stream
        box.models.append(model)
        return model

    monkeypatch.setattr(coding_agent, "bedrock_model", scripted)        # the coding agent and the planner, through build_agent
    monkeypatch.setattr(review, "bedrock_model", scripted)              # the reviewer
    return box


def _only_claude_is_sent_claudes_fields(bedrock, model_id):
    """Every request went to this model, and held Claude's request fields and cache points only if it is Claude."""
    claude = model_id == CLAUDE
    assert bedrock.requests and all(request["modelId"] == model_id for request in bedrock.requests)
    assert all(("additionalModelRequestFields" in request) == claude for request in bedrock.requests)
    assert all(("cachePoint" in str(request)) == claude for request in bedrock.requests)
    assert all(model.client.meta.config.read_timeout == (120 if claude else 900) for model in bedrock.models)


@pytest.mark.parametrize("model_id", [GPT, CLAUDE])
def test_a_whole_run_on_a_gpt_model_codes_winds_down_and_counts_as_it_does_on_claude(sandbox, bedrock, monkeypatch, model_id):
    """One script, under a GPT id and under a Claude id: the agent reads, edits, runs the checks and commits with
    its real tools, is told the budget is low on the output of its fifth call, hands the rest on and finishes. The
    reviewer and the pull request description are model calls too. Every call reports 1,200 tokens, no cache fields."""
    from agent.tools import shell as shell_tool

    monkeypatch.setattr(shell_tool, "WORKSPACE_ROOT", sandbox.work)     # the shell tool reads the root once, on import
    monkeypatch.setattr(review, "review", REVIEW)
    store.update_project("demo", model_id=model_id, max_tokens=12_000, wind_down_turns=5)
    the_rest = ("The pull request fixes add() for two numbers. Still to do: accept any number of arguments in calc.py, "
                "with tests for none, one and many.")
    bedrock.answer = _script(
        worker=[
            [("read_file", {"path": "calc.py"}), ("read_file", {"path": "test_calc.py"})],      # two calls in one message
            [("edit_file", {"path": "calc.py", "old_text": "b + a", "new_text": "a + b"})],
            [("run_checks", {})],
            [("save_progress", {"note": "add() adds its two arguments in order; the checks pass."})],
            [("shell", {"command": "git commit -qam 'fix add' && git log --oneline -1"})],      # the fifth call: 6,000 of 12,000 used
            [("file_follow_up", {"title": "Make add() accept any number of arguments", "description": the_rest})],
            ["Fixed add() for two numbers; the rest is handed on."],
            ["This covers part of the issue: add() for two numbers."],                         # the pull request description
        ],
        reviewer=[['```json\n{"verdict": "approve", "summary": "add() adds.", "findings": []}\n```']])

    item = sandbox.start(None)
    assert item["status"] == store.IN_REVIEW and item["pr_number"] == 7 and item["follow_up"] == "101"
    assert _git(sandbox.remote, "show", f"{item['branch']}:calc.py") == RIGHT          # the tools really ran, and it was pushed
    assert factory_tools.progress_note == "add() adds its two arguments in order; the checks pass."
    # Nine model calls: seven of the coding turn, the reviewer's, and the description. Each token is counted once.
    assert len(bedrock.requests) == 9
    assert item["tokens"] == {"input_tokens": 9000, "output_tokens": 1800, "cache_read_tokens": 0, "cache_write_tokens": 0}
    assert store.get_usage("demo")["input_tokens"] == 9000 and store.get_usage("demo")["output_tokens"] == 1800
    # With five calls' worth kept back, the budget is low once the fifth call is counted...
    [told] = _events("wind_down")
    assert told["message"].startswith("6,000 of 12,000 tokens used") and told["data"]["reserve"] == 6000
    # ...and the agent reads so once, on the output of the tool that call asked for, before its sixth call.
    noticed = [n for n, request in enumerate(bedrock.requests) if "Budget notice from the factory" in _read(request)]
    assert noticed == [5] and "toolResult" in bedrock.requests[5]["messages"][-1]["content"][0]
    assert "has used 6,000 of its 12,000 tokens" in _read(bedrock.requests[5]) and "fix add" in _read(bedrock.requests[5])
    assert "follow-up recorded as a task" in _read(bedrock.requests[6])                 # allowed, now that it was told
    # What went out is the smaller change, with the model's description, the review and the hand-over.
    body = sandbox.opened[0]["body"]
    assert body.startswith("This covers part of the issue: add() for two numbers.\n")
    assert "**This covers part of the issue.**" in body and "**Automated review:** approve - add() adds." in body
    assert sandbox.tracker.issues["101"].title == "Make add() accept any number of arguments"
    assert _events("checks")[-1]["message"].startswith("all checks passed")
    _only_claude_is_sent_claudes_fields(bedrock, model_id)

    # Without a wind-down the same calls end the attempt once they pass the budget: after the third, here.
    sandbox.tracker.add(2, "add() is slow", "Make it faster.")
    store.update_project("demo", max_tokens=3000, wind_down_turns=0)
    del bedrock.requests[:]
    bedrock.answer = _script(worker=[[("read_file", {"path": "calc.py"})]] * 4)
    failed = sandbox.start(None, item_id="2")
    assert failed["status"] == store.FAILED and "more than its budget of 3,000 tokens" in failed["error"]
    assert len(bedrock.requests) == 3 and failed["tokens"]["input_tokens"] == 3000 and failed["tokens"]["output_tokens"] == 600
    assert _events("wind_down", "2") == []


def test_a_review_on_a_gpt_model_gives_its_verdict_however_the_reply_is_laid_out(bedrock, tmp_path, monkeypatch):
    """`review()` with the reviewer's real agent: it reads a file, then replies. The verdict is text, so it is the
    same under either id; what differs is the request."""
    from agent import coding_agent

    monkeypatch.setattr(workspace, "WORKSPACE_ROOT", tmp_path)
    (tmp_path / "calc.py").write_text(WRONG)
    verdict = {"verdict": "request_changes", "summary": "add() subtracts.", "findings": [
        {"severity": "blocking", "file": "calc.py", "line": 2, "comment": "returns a - b instead of a + b"},
        {"severity": "note", "file": "test_calc.py", "line": 1, "comment": "nothing tests add({}, 1)"}]}
    said = json.dumps(verdict, indent=2)        # how `us.openai.gpt-6.2-sol` really answered: the object, and nothing else
    replies = {
        "the object and nothing else": said,
        "on one line": json.dumps(verdict),
        "in a fence": f"I read calc.py.\n\n```json\n{said}\n```",
        "in a fence, then a closing sentence": f"```json\n{said}\n```\n\nLet me know if you want the fix as a patch.",
        "then a closing sentence": f"{said}\n\nThat is the only blocking problem.",
        "then a closing sentence with a brace in it": f"{said}\n\nAn empty `{{}}` is still accepted, which is fine.",
    }
    # The second call as Bedrock reports one whose prompt it cached by itself: cached tokens outside `inputTokens`.
    cached = {"inputTokens": 282, "outputTokens": 5, "totalTokens": 5245, "cacheReadInputTokens": 4958, "cacheWriteInputTokens": 0}

    def reviewed(model_id, *replies):
        del bedrock.requests[:], bedrock.models[:]
        answers = iter([_says(("read_file", {"path": "calc.py"})), *replies])
        bedrock.answer = lambda _request: next(answers)
        return asyncio.run(review.review(model_id, "add() returns the wrong result", "It should return the sum.", "the diff"))

    for model_id in (GPT, CLAUDE):
        for layout, reply in replies.items():
            got, usage = reviewed(model_id, _says(reply, usage=cached))
            assert got == verdict, layout                               # parsed: not the fallback, and nothing lost
            assert usage == {"input_tokens": 1000 + 5240, "output_tokens": 205, "cache_read_tokens": 4958, "cache_write_tokens": 0}
            assert len(bedrock.requests) == 2 and WRONG in _read(bedrock.requests[1])      # it read the file it asked for
            _only_claude_is_sent_claudes_fields(bedrock, model_id)
        # A reply with no verdict in it, or none at all after the last tool result, is an approval with a note on
        # either model, and what it cost is still counted.
        for reply in (_says("Looks right to me."), _says()):
            got, usage = reviewed(model_id, reply)
            assert got == {"verdict": "approve", "summary": "The reviewer's reply could not be parsed; treated as no findings.", "findings": []}
            assert usage == {"input_tokens": 2000, "output_tokens": 400, "cache_read_tokens": 0, "cache_write_tokens": 0}

    # The reviewer on a GPT model is the same agent, asked without anything only Claude takes.
    reviewed(GPT, _says(said))
    first = bedrock.requests[0]
    assert first["system"] == [{"text": review.REVIEW_PROMPT}] and set(first) == {"modelId", "messages", "system", "toolConfig", "inferenceConfig"}
    assert [tool["toolSpec"]["name"] for tool in first["toolConfig"]["tools"]] == ["read_file", "list_dir", "get_code_context"]
    assert "<diff>\nthe diff\n</diff>" in _read(first) and first["inferenceConfig"]["maxTokens"] >= coding_agent.FALLBACK_MAX_TOKENS
    reviewed(CLAUDE, _says(said))
    assert bedrock.requests[0]["additionalModelRequestFields"] == coding_agent.LIVE_STREAM_FIELDS[0]

    # The words after a verdict never change which object is the verdict, and a reply that parsed before parses as it did.
    assert review.parse_verdict(f'{{"verdict": "request_changes"}} was my first thought. {said}') == verdict
    assert review.parse_verdict(f"{said}\n\nUnbalanced: {{ and }} and {{.") == verdict
    assert review.parse_verdict('{"verdict": "request_changes", "findings": []} Done {now}.')["verdict"] == "approve"   # nothing blocking
    assert review.parse_verdict("{}} {{ }")["summary"].startswith("The reviewer's reply could not be parsed")


def test_a_prd_is_planned_on_a_gpt_model_from_its_submit_plan_call_also_when_it_first_answers_in_text(sandbox, bedrock):
    """The PRD path of a run with the planner's real agent on a GPT id. The plan is an ordinary tool call."""
    from botocore.validate import ParamValidator

    store.update_project("demo", model_id=GPT)
    sandbox.tracker.add(9, "PRD: subtraction support", "Users need subtract() and docs.", labels=["factory", "prd"])
    bedrock.answer = _script(planner=[
        [("read_file", {"path": "calc.py"})],
        [("submit_plan", {"tasks": SUBTRACTION})],
        ["Three tasks: subtract(), then its documentation and its command."]])
    item = sandbox.start(None, item_id="9", kind="prd")
    assert item["status"] == store.PLANNED and item["plan"] == SUBTRACTION == factory_tools.submitted_plan
    assert sorted(item["plan_issues"]) == ["cli", "docs", "impl"] and sandbox.branches() == ["main"]
    assert item["tokens"] == {"input_tokens": 3000, "output_tokens": 600, "cache_read_tokens": 0, "cache_write_tokens": 0}
    first = bedrock.requests[0]
    assert "<prd id=\"9\">\nPRD: subtraction support" in _read(first) and "calc.py" in _read(first)
    assert [tool["toolSpec"]["name"] for tool in first["toolConfig"]["tools"]] == ["shell", "read_file", "list_dir", "get_code_context", "submit_plan"]
    assert "plan accepted: 3 tasks" in _read(bedrock.requests[2])
    _only_claude_is_sent_claudes_fields(bedrock, GPT)

    # It answers in text first, with reasoning it keeps to itself (as measured), and is asked again. The plan it
    # then submits is refused by the tool for what is wrong with it, and the one after that is taken.
    sandbox.tracker.add(10, "PRD: subtraction, again", "Users need subtract() and docs.", labels=["factory", "prd"])
    del bedrock.requests[:]
    bedrock.answer = _script(planner=[
        [KEPT_TO_ITSELF, "The plan: 1. Add subtract(). 2. Document it. 3. Add a command."],
        [("submit_plan", {"tasks": [{"key": "impl", "title": "Add subtract()"}]})],
        [("submit_plan", {"tasks": SUBTRACTION[:2]})],
        ["Submitted: two tasks."]])
    item = sandbox.start(None, item_id="10", kind="prd")
    assert item["status"] == store.PLANNED and item["plan"] == SUBTRACTION[:2] == factory_tools.submitted_plan
    assert _read(bedrock.requests[1]) == "No valid plan has been submitted yet. Call submit_plan with the full task list now."
    assert "error: the plan was rejected" in _read(bedrock.requests[2]) and "plan accepted: 2 tasks" in _read(bedrock.requests[3])
    assert len(bedrock.requests) == 4 and item["tokens"]["input_tokens"] == 4000 and item["tokens"]["output_tokens"] == 800
    # The reasoning it kept to itself goes back with the conversation as it came, in a request Bedrock's own
    # definition of one accepts.
    replayed = bedrock.requests[1]["messages"][1]["content"]
    assert replayed[0] == {"reasoningContent": {"redactedContent": KEPT_TO_ITSELF}} and replayed[1]["text"].startswith("The plan: 1.")
    converse_stream = bedrock.models[0].client.meta.service_model.operation_model("ConverseStream").input_shape
    assert all(ParamValidator().validate(request, converse_stream).generate_report() == "" for request in bedrock.requests)
    _only_claude_is_sent_claudes_fields(bedrock, GPT)


@pytest.mark.parametrize("model_id", [GPT, CLAUDE])
def test_a_response_cut_off_for_length_is_carried_on_from_and_paid_for_on_a_gpt_model_as_on_claude(bedrock, monkeypatch, model_id):
    """Bedrock ends a response that reached the output limit with the stop reason `max_tokens`, whatever the model.
    The agent library raises on it; the run tells the agent why and goes on, up to three times a turn."""
    from strands import tool
    from strands.types.exceptions import MaxTokensReachedException

    from agent import coding_agent

    written = []

    @tool
    def write(content: str) -> str:
        """Write the file."""
        written.append(content)
        return "written"

    def asked(answers, max_tokens=100_000):
        del bedrock.requests[:], written[:]
        responses = iter(answers)
        bedrock.answer = lambda _request: next(responses)
        run = factory_run.Run({"project": {"id": "demo", "model_id": model_id, "max_tokens": max_tokens}, "item": {"item_id": "1"},
                               "lock": {"owner": "o", "fence": 1}})
        return run, coding_agent.build_agent(run.model_id, tools=[write], system_prompt="Be brief.", quiet=True)

    def cut_off():
        return _says("The whole file at once:", ("write", '{"content": "def add(a, b):\\n    retu'), stop="max_tokens")

    monkeypatch.setattr(factory_run.store, "add_event", lambda *a, **k: None)
    run, agent = asked([cut_off(), cut_off(), _says(("write", {"content": RIGHT})), _says("done in smaller steps")])
    assert asyncio.run(run.ask(agent, "do the task")) == "done in smaller steps"
    assert [_read(request) for request in bedrock.requests] == ["do the task", factory_run.CUTOFF_PROMPT, factory_run.CUTOFF_PROMPT, "written"]
    assert [e["kind"] for e in run.transcript if e.get("type") == "status"] == ["cutoff", "cutoff"]
    assert written == [RIGHT]                                           # the calls that were cut off never ran
    assert all(request["inferenceConfig"]["maxTokens"] >= coding_agent.FALLBACK_MAX_TOKENS for request in bedrock.requests)
    # The responses that were cut off were paid for: all four calls are in the run's tokens.
    assert run.tokens == {"input_tokens": 4000, "output_tokens": 800, "cache_read_tokens": 0, "cache_write_tokens": 0}
    assert list(run.calls) == [1200] * 4 and run.turn_usage == {}
    _only_claude_is_sent_claudes_fields(bedrock, model_id)

    # So a run whose responses keep being cut off still ends at its budget: the second call here passes 2,000.
    run, agent = asked([cut_off(), cut_off(), cut_off()], max_tokens=2000)
    with pytest.raises(factory_run.GaveUp, match="more than its budget of 2,000 tokens"):
        asyncio.run(run.ask(agent, "do the task"))
    assert len(bedrock.requests) == 2 and run.tokens["input_tokens"] == 2000 and run.tokens["output_tokens"] == 400
    # And one cut off every time fails the turn after the fourth, as before.
    run, agent = asked([cut_off() for _ in range(5)])
    with pytest.raises(MaxTokensReachedException):
        asyncio.run(run.ask(agent, "do the task"))
    assert len(bedrock.requests) == factory_run.MAX_CUTOFFS + 1 and run.tokens["input_tokens"] == 3000


# ---- saving the dependency cache -------------------------------------------

# Stands in for npm, without a network: `npm ci` "installs" one package, anything else (`npm test`) passes.
# Each invocation is a line in `npm.log` beside it.
NPM_STUB = """#!/bin/sh
echo "$*" >> "$(dirname "$0")/npm.log"
if [ "$1" = ci ]; then
    mkdir -p node_modules/left-pad && echo 'module.exports = pad' > node_modules/left-pad/index.js || exit 1
    [ -z "$STUB_NPM_BYTES" ] || head -c "$STUB_NPM_BYTES" /dev/urandom > node_modules/left-pad/blob.bin
    [ -z "$STUB_NPM_FAILS" ] || { echo 'npm error the registry cannot be reached' >&2; exit 1; }
fi
"""
S3_WRITES = {"PutObject", "CreateMultipartUpload", "UploadPart", "CompleteMultipartUpload"}


@pytest.fixture
def node(sandbox, tmp_path, monkeypatch):
    """The sandbox with a Node project in it whose setup is detected (`npm ci`, so the dependency cache covers
    it), in a deployment with an image id and a bucket. `npm` is a stub.

    `node.key` is the cache key of what main installs. `node.saves` is what each `depcache.save` returned,
    `node.archives()` what is under `deps/` in the bucket once every save that was started has finished, and
    `node.s3_calls` every S3 call the sandbox's code made: (operation, path). `node.installs()` is how many
    times `npm ci` ran, `node.downloads` every `depcache.Download` that was started, `node.download` the file
    one writes, and `node.bucket` an S3 client of the test's own, which is in none of those lists."""
    import os

    import boto3

    from agent import depcache
    from factory import config

    _change_main(sandbox, {"package.json": json.dumps({"name": "demo", "scripts": {"test": "node test.js"}}),
                           "package-lock.json": '{"lockfileVersion": 3}\n', ".gitignore": "__pycache__/\nnode_modules/\n"},
                 remove=[".cloudagent/factory.json"])
    stub = tmp_path / "bin" / "npm"
    stub.parent.mkdir()
    stub.write_text(NPM_STUB)
    stub.chmod(0o755)
    # On PATH, and still there in the login shell the setup commands and the checks run in (`bash -lc`):
    # /etc/profile sets PATH afresh on some systems, and BASH_ENV is read after it.
    (tmp_path / "bash_env").write_text(f'export PATH="{stub.parent}:$PATH"\n')
    monkeypatch.setenv("PATH", f"{stub.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("BASH_ENV", str(tmp_path / "bash_env"))
    monkeypatch.setenv("FACTORY_IMAGE_ID", "build-1")
    # Not part of a Node plan, but never a developer's real caches should one become part of it.
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "caches" / "uv"))
    monkeypatch.setenv("PIP_CACHE_DIR", str(tmp_path / "caches" / "pip"))

    s3 = boto3.client("s3", region_name=config.REGION)
    s3.create_bucket(Bucket="artifacts", CreateBucketConfiguration={"LocationConstraint": config.REGION})
    monkeypatch.setattr(config, "BUCKET_NAME", "artifacts")
    # Every client made from here on is the sandbox's (this fixture's own `s3` is not): record what it calls.
    calls, client = [], boto3.client

    def recording(service, *args, **kwargs):
        made = client(service, *args, **kwargs)
        if service == "s3":
            made.meta.events.register("before-call.s3", lambda model, params, **_: calls.append((model.name, params["url_path"])))
        return made

    monkeypatch.setattr(boto3, "client", recording)
    saves, save = [], depcache.save
    monkeypatch.setattr(depcache, "save", lambda *args: saves.append(save(*args)) or saves[-1])
    downloads, begin = [], depcache.Download.start
    monkeypatch.setattr(depcache.Download, "start", lambda self: downloads.append(self) or begin(self))

    def stored():
        listed = s3.list_objects_v2(Bucket="artifacts", Prefix="deps/").get("Contents", [])
        return {o["Key"]: s3.get_object(Bucket="artifacts", Key=o["Key"])["Body"].read() for o in listed}

    def archives():
        for thread in filter(None, saves):
            thread.join(30)
            assert not thread.is_alive()
        return stored()

    sandbox.key = depcache.plan(tmp_path / "seed", ["npm ci"], "detected", store.get_project("demo")).key
    def installs():
        log = stub.with_name("npm.log")
        return log.read_text().splitlines().count("ci") if log.exists() else 0

    sandbox.saves, sandbox.stored, sandbox.archives, sandbox.s3_calls = saves, stored, archives, calls
    sandbox.installs, sandbox.downloads, sandbox.bucket = installs, downloads, s3
    sandbox.download = tmp_path / factory_run.DEPS_DOWNLOAD
    # The frozen copy and the local archive of a save, and what a restore downloads.
    sandbox.scratch = [tmp_path / ".depcache", tmp_path / ".depcache.tgz", sandbox.download]
    return sandbox


def _setup_event(item_id="1"):
    (event,) = _events("setup", item_id)
    return event


def _members(archive: bytes) -> dict:
    """The files in an archive, by name, with their contents."""
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        return {member.name: tar.extractfile(member).read() for member in tar.getmembers() if member.isreg()}


def _fixed(node):
    return [lambda: node.write(RIGHT), lambda: "Fixed add()."]


def _cache(key, saving, outcome="none", reason=""):
    """What a `setup` event says about the dependency cache when nothing was unpacked."""
    return {"key": key, "outcome": outcome, "reason": reason, "download_seconds": 0, "wait_seconds": 0, "unpack_seconds": 0,
            "saving": saving}


# What a `setup` event's message was before there was a dependency cache, and still is without one.
AS_IT_WAS = r"cloned in \d+s; dependencies installed in \d+s"


def _next_run(node, monkeypatch):
    """A fresh sandbox for the next item: nothing of the last run is on its disk."""
    import shutil

    shutil.rmtree(node.work)
    monkeypatch.setattr(factory_run, "repo_ready", False)
    node.tracker.add(2, "another change", "Change it again.")
    return [lambda: node.write(RIGHT + "# again\n"), lambda: "Changed."]


def test_a_run_that_installed_its_dependencies_leaves_them_in_s3_and_on_the_project_for_the_next_run(node, monkeypatch):
    import hashlib

    from agent import depcache

    item = node.start(_fixed(node))
    assert item["status"] == store.IN_REVIEW and len(node.opened) == 1
    event = _setup_event()
    assert event["data"]["installs"][0]["command"] == "npm ci" and event["data"]["installs"][0]["ok"]
    assert event["data"]["deps_cache"] == _cache(node.key, True) and node.downloads == []       # nothing was recorded: no link
    # There was nothing to restore, so the text is as it was, and says that what was installed is being kept.
    assert re.fullmatch(AS_IT_WAS + "; saving them to the cache", event["message"])
    assert depcache.plan(node.work, ["npm ci"], "detected", store.get_project("demo")).key == node.key

    stored = node.archives()
    record = store.get_project("demo")["deps_cache"]
    assert set(record) == {"key", "sha256", "bytes", "at"} and record["key"] == node.key
    assert list(stored) == [f"deps/demo/{node.key}/{record['sha256']}.tgz"]
    archive = stored[f"deps/demo/{node.key}/{record['sha256']}.tgz"]
    assert hashlib.sha256(archive).hexdigest() == record["sha256"] and len(archive) == record["bytes"]
    assert _members(archive) == {"node_modules/left-pad/index.js": b"module.exports = pad\n"}
    # It is what the dispatcher hands the next sandbox a link to.
    link = dispatch.deps_link(store.get_project("demo"), {"item_id": "2"})
    assert (link["key"], link["sha256"], link["bytes"]) == (node.key, record["sha256"], len(archive))
    # The sandbox may write to the bucket and nothing else: no read, no list, under deps/ or anywhere.
    assert {name for name, _ in node.s3_calls} == {"PutObject"}
    assert [name for name, path in node.s3_calls if "/deps/" in path] == ["PutObject"]
    assert not any(path.exists() for path in node.scratch)                   # the frozen copy and the local archive are gone

    # The next run from the same base needs the same thing, and has it from there: nothing is installed or saved again.
    monkeypatch.setenv("STUB_NPM_FAILS", "1")                                # an install now would fail, were there one
    again = node.start(_next_run(node, monkeypatch), item_id="2")
    assert again["status"] == store.IN_REVIEW and len(node.opened) == 2 and node.installs() == 1
    assert (node.work / "node_modules" / "left-pad" / "index.js").read_text() == "module.exports = pad\n"
    event = _setup_event("2")
    said = event["data"]["deps_cache"]
    assert set(said) == {"key", "outcome", "reason", "download_seconds", "wait_seconds", "unpack_seconds", "saving"}
    assert (said["key"], said["outcome"], said["reason"], said["saving"]) == (node.key, "hit", "", False)
    assert said["download_seconds"] >= 0 and said["wait_seconds"] >= 0 and said["unpack_seconds"] >= 0
    assert event["data"]["installs"] == [{"command": "npm ci", "seconds": 0, "ok": True, "restored": True}]
    # The history says so: restored, how long the run waited for it, and nothing about an install or a save.
    told = re.fullmatch(r"cloned in \d+s; dependencies restored from the cache in (\d+)s \(download (\d+)s, unpack (\d+)s\)", event["message"])
    assert told and told.group(1) == f"{float(said['wait_seconds']) + float(said['unpack_seconds']):.0f}"
    assert told.group(2) == f"{float(said['download_seconds']):.0f}" and told.group(3) == f"{float(said['unpack_seconds']):.0f}"
    assert "already failing: none" in _baseline("2")["message"]
    # It came through the link and nothing else: the sandbox's own role still read nothing, and wrote nothing new.
    assert node.fetched == [f"deps/demo/{node.key}/{record['sha256']}.tgz"] and len(node.downloads) == 1
    assert len(node.saves) == 1 and node.archives() == stored and store.get_project("demo")["deps_cache"] == record
    assert {name for name, _ in node.s3_calls} == {"PutObject"}
    assert [name for name, path in node.s3_calls if "/deps/" in path] == ["PutObject"]
    assert not any(path.exists() for path in node.scratch)                   # the downloaded archive is gone as well


def test_a_large_archive_is_uploaded_in_parts_and_still_nothing_is_read_back(node, monkeypatch):
    import hashlib

    monkeypatch.setenv("STUB_NPM_BYTES", "10000000")             # random bytes: the archive is as large, over boto3's 8 MB
    assert node.start(_fixed(node))["status"] == store.IN_REVIEW
    stored = node.archives()
    record = store.get_project("demo")["deps_cache"]
    archive = stored[f"deps/demo/{node.key}/{record['sha256']}.tgz"]
    assert hashlib.sha256(archive).hexdigest() == record["sha256"] and len(archive) == record["bytes"] > 10_000_000
    written = [name for name, path in node.s3_calls if "/deps/" in path]
    assert written[0] == "CreateMultipartUpload" and written[-1] == "CompleteMultipartUpload" and written.count("UploadPart") == 2
    assert {name for name, _ in node.s3_calls} <= S3_WRITES


def _held_packing(monkeypatch):
    """Packing waits until the test lets it go on: (it has begun, let it go on)."""
    import threading

    from agent import depcache

    begun, go_on, pack = threading.Event(), threading.Event(), depcache.pack

    def held(*args):
        begun.set()
        assert go_on.wait(60)
        return pack(*args)

    monkeypatch.setattr(depcache, "pack", held)
    return begun, go_on


def test_the_run_reaches_the_baseline_and_the_agent_while_the_cache_is_still_being_saved(node, monkeypatch):
    begun, go_on = _held_packing(monkeypatch)
    seen = {}

    def work():
        seen["events"] = [e["kind"] for e in store.list_events("demo", "1")]
        seen["saving"] = begun.wait(30) and node.saves[0].is_alive()
        seen["recorded"], seen["stored"] = store.get_project("demo").get("deps_cache"), node.stored()
        node.write(RIGHT)

    try:
        item = node.start([work, lambda: "Fixed add()."])
        # The agent was at work, after the baseline, with the save still to do. Nothing was the project's cache yet.
        assert "baseline" in seen["events"]
        assert seen["saving"] and seen["recorded"] is None and seen["stored"] == {}
        # The whole run ended without it, too: the thread is never waited for.
        assert item["status"] == store.IN_REVIEW and len(node.opened) == 1
        assert node.saves[0].is_alive() and "deps_cache" not in store.get_project("demo") and node.stored() == {}
    finally:
        go_on.set()
    stored = node.archives()
    record = store.get_project("demo")["deps_cache"]
    assert list(stored) == [f"deps/demo/{node.key}/{record['sha256']}.tgz"] and record["key"] == node.key


def test_what_is_saved_is_the_install_not_what_the_agent_did_to_node_modules_afterwards(node, monkeypatch):
    begun, go_on = _held_packing(monkeypatch)
    modules = node.work / "node_modules"

    def work():
        assert begun.wait(30)                                     # the copy is made; nothing is packed yet
        (modules / "added-later").mkdir()
        (modules / "added-later" / "index.js").write_text("module.exports = later\n")              # the agent installs a package
        (modules / "left-pad" / "index.js.new").write_text("module.exports = patched\n")
        (modules / "left-pad" / "index.js.new").rename(modules / "left-pad" / "index.js")           # ...and one is replaced
        (modules / ".cache").mkdir()
        (modules / ".cache" / "built.js").write_text("built\n")                                    # a build tool's own files
        node.write(RIGHT)

    try:
        assert node.start([work, lambda: "Fixed add()."])["status"] == store.IN_REVIEW
    finally:
        go_on.set()
    (archive,) = node.archives().values()
    assert _members(archive) == {"node_modules/left-pad/index.js": b"module.exports = pad\n"}
    assert (modules / "added-later" / "index.js").exists() and (modules / "left-pad" / "index.js").read_text() == "module.exports = patched\n"


def test_with_the_setting_off_the_dependency_cache_is_never_called(node, monkeypatch):
    from agent import depcache

    store.update_project("demo", cache_dependencies=False)
    called = []
    for name in ("plan", "save", "freeze", "pack", "unpack", "discard", "Download"):
        monkeypatch.setattr(depcache, name, lambda *args, name=name: called.append(name))
    item = node.start(_fixed(node))
    assert item["status"] == store.IN_REVIEW and len(node.opened) == 1
    assert called == [] and node.stored() == {} and "deps_cache" not in store.get_project("demo")
    assert "deps_cache" not in _setup_event()["data"] and not any("/deps/" in path for _, path in node.s3_calls)
    assert re.fullmatch(AS_IT_WAS, _setup_event()["message"])                 # and the history reads as it always did


def test_with_the_setting_off_a_link_in_the_payload_is_not_followed_and_the_install_runs(node, monkeypatch):
    from agent import depcache

    assert node.start(_fixed(node))["status"] == store.IN_REVIEW
    stored, record = node.archives(), store.get_project("demo")["deps_cache"]
    link = dispatch.deps_link(store.get_project("demo"), {"item_id": "2"})               # signed while it was on
    assert link["key"] == node.key and link["url"]
    store.update_project("demo", cache_dependencies=False)
    monkeypatch.setattr(dispatch, "deps_link", lambda project, item: link)
    called = []
    for name in ("plan", "save", "freeze", "pack", "unpack", "discard", "Download"):
        monkeypatch.setattr(depcache, name, lambda *args, name=name: called.append(name))

    again = node.start(_next_run(node, monkeypatch), item_id="2")
    assert again["status"] == store.IN_REVIEW and len(node.opened) == 2
    assert called == [] and node.downloads == [] and node.fetched == [] and node.installs() == 2
    event = _setup_event("2")
    assert "deps_cache" not in event["data"] and event["data"]["installs"][0].keys() == {"command", "seconds", "ok"}
    assert re.fullmatch(AS_IT_WAS, event["message"])
    assert len(node.saves) == 1 and node.archives() == stored and store.get_project("demo")["deps_cache"] == record
    assert not any(path.exists() for path in node.scratch)


@pytest.mark.parametrize("why", ["a setup command failed", "the setup is not covered", "the archive exceeds the cap",
                                 "there is no bucket"])
def test_nothing_is_saved_or_recorded_when(node, monkeypatch, why):
    from agent import depcache
    from factory import config

    expected, before = _cache(node.key, False), None
    if why == "a setup command failed":
        monkeypatch.setenv("STUB_NPM_FAILS", "1")                 # with half a node_modules already written
    elif why == "the setup is not covered":
        store.update_project("demo", setup=["echo ready"])        # a command of the project's own: nothing is known about it
        expected = None
    elif why == "the archive exceeds the cap":
        monkeypatch.setattr(depcache, "MAX_ARCHIVE_BYTES", 16)
        expected = _cache(node.key, True)                         # it was started, and stopped at the cap
    else:
        monkeypatch.setattr(config, "BUCKET_NAME", "")

    item = node.start(_fixed(node))
    assert item["status"] == store.IN_REVIEW and len(node.opened) == 1
    event = _setup_event()
    assert event["data"].get("deps_cache") == expected            # (an event doesn't store a None)
    assert re.fullmatch(AS_IT_WAS + {"a setup command failed": r" \(1 of 1 commands failed\)",
                                     "the archive exceeds the cap": "; saving them to the cache"}.get(why, ""), event["message"])
    assert len(node.saves) == (1 if why == "the archive exceeds the cap" else 0)
    assert node.archives() == {} and store.get_project("demo").get("deps_cache") == before
    assert not any("/deps/" in path for _, path in node.s3_calls) and not any(path.exists() for path in node.scratch)


def test_a_rework_never_saves_its_branchs_dependencies_as_the_projects_cache(node, monkeypatch):
    import shutil

    def first():
        (node.work / "package-lock.json").write_text('{"lockfileVersion": 3, "packages": {"left-pad": {}}}\n')
        _git(node.work, "add", "-A")
        node.write(RIGHT, "fix add, add a package")

    store.update_project("demo", cache_dependencies=False)        # so that nothing is recorded before the rework
    item = node.start([first, lambda: "Fixed add()."])
    assert item["status"] == store.IN_REVIEW and node.saves == []
    store.update_project("demo", cache_dependencies=True)

    assert sync.rework(store.get_project("demo"), item, "desktop app", "Name the arguments x and y.")
    again = node.start([lambda: node.write("def add(x, y):\n    return x + y\n", "rename"), lambda: "Renamed."])
    assert again["status"] == store.IN_REVIEW and "This is a rework." in node.agent.prompts[0]
    (saved,) = [e["data"]["deps_cache"] for e in _events("setup") if "deps_cache" in e["data"]]       # the rework's; the first had it off
    assert saved["saving"] is False and saved["key"] != node.key                # covered, with the branch's own lockfile
    assert node.saves == [] and node.archives() == {} and "deps_cache" not in store.get_project("demo")

    # A run that starts from the base branch does, and what it records is the base branch's key.
    shutil.rmtree(node.work)
    monkeypatch.setattr(factory_run, "repo_ready", False)
    node.tracker.add(2, "another change", "Change it again.")
    assert node.start([lambda: node.write(RIGHT + "# again\n"), lambda: "Changed."], item_id="2")["status"] == store.IN_REVIEW
    assert _setup_event("2")["data"]["deps_cache"] == _cache(node.key, True)
    assert len(node.archives()) == 1 and store.get_project("demo")["deps_cache"]["key"] == node.key


@pytest.mark.parametrize("broken", ["the plan", "the frozen copy", "the upload", "the record on the project"])
def test_a_failure_while_saving_the_dependency_cache_leaves_the_run_as_it_would_have_been(node, monkeypatch, capsys, broken):
    import boto3
    from botocore.exceptions import ClientError

    from agent import depcache

    def refuse(*_args, **_kwargs):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "not allowed"}}, "PutObject")

    if broken == "the plan":
        monkeypatch.setattr(depcache, "plan", lambda *args: 1 / 0)
    elif broken == "the frozen copy":
        monkeypatch.setattr(depcache, "freeze", lambda *args: 1 / 0)
    elif broken == "the upload":
        client = boto3.client

        def without_upload(service, *args, **kwargs):
            made = client(service, *args, **kwargs)
            if service == "s3":
                made.upload_file = refuse
            return made

        monkeypatch.setattr(boto3, "client", without_upload)
    else:
        update = store.update_project
        monkeypatch.setattr(store, "update_project",
                            lambda project_id, **attrs: refuse() if "deps_cache" in attrs else update(project_id, **attrs))

    item = node.start(_fixed(node))
    stored = node.archives()
    # The run did what it does without a cache: the checks ran before and after, and the pull request is open.
    assert item["status"] == store.IN_REVIEW and len(node.opened) == 1 and not item.get("error")
    assert [e["kind"] for e in store.list_events("demo", "1")].count("baseline") == 1
    assert "already failing: none" in _baseline("1")["message"]
    assert _setup_event()["data"].get("deps_cache") == {
        "the plan": None, "the frozen copy": _cache(node.key, False)}.get(broken, _cache(node.key, True))
    # Nothing is the project's cache, so the next run tries again. An archive that did arrive is simply never pointed at.
    assert "deps_cache" not in store.get_project("demo") and len(stored) == (1 if broken == "the record on the project" else 0)
    assert f"[factory] dependency cache not {'used' if broken == 'the plan' else 'saved'}: " in capsys.readouterr().out
    assert not any(path.exists() for path in node.scratch)


# ---- restoring the dependency cache ----------------------------------------

OTHER_LOCKFILE = '{"lockfileVersion": 3, "packages": {"left-pad": {}}}\n'


def _archive(members: dict) -> bytes:
    """An archive as `depcache.pack` makes them, holding these files: name -> contents."""
    import io
    import tarfile

    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        for name, content in members.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
    return packed.getvalue()


def _plant(node, body: bytes, key=None, sha256=None, stored=True) -> dict:
    """Record `body` as the project's dependency cache, as a run that saved it would have: the record."""
    import hashlib

    record = {"key": key or node.key, "sha256": sha256 or hashlib.sha256(body).hexdigest(), "bytes": len(body),
              "at": "2025-01-01T00:00:00Z"}
    if stored:
        node.bucket.put_object(Bucket="artifacts", Key=f"deps/demo/{record['key']}/{record['sha256']}.tgz", Body=body)
    store.update_project("demo", deps_cache=record)
    return record


def test_the_download_is_under_way_before_the_clone_begins(node, monkeypatch):
    assert node.start(_fixed(node))["status"] == store.IN_REVIEW
    node.archives()
    seen, clone = [], workspace.ensure_repo

    def cloning(*args):
        seen.append({"downloads started": len(node.downloads), "checkout": node.work.exists()})
        return clone(*args)

    monkeypatch.setattr(workspace, "ensure_repo", cloning)
    again = node.start(_next_run(node, monkeypatch), item_id="2")
    assert again["status"] == store.IN_REVIEW and seen == [{"downloads started": 1, "checkout": False}]
    assert _setup_event("2")["data"]["deps_cache"]["outcome"] == "hit" and node.installs() == 1
    assert node.downloads[0].into == node.download and not node.download.is_relative_to(node.work)


@pytest.mark.parametrize("changed", ["the lockfile", "the setup commands", "the sandbox image"])
def test_a_cache_made_for_other_dependencies_is_dropped_and_the_install_runs(node, monkeypatch, changed):
    from agent import depcache

    assert node.start(_fixed(node))["status"] == store.IN_REVIEW
    stored, record = node.archives(), store.get_project("demo")["deps_cache"]
    if changed == "the lockfile":
        _change_main(node, {"package-lock.json": OTHER_LOCKFILE})
    elif changed == "the setup commands":
        store.update_project("demo", setup=["echo ready"])        # the project gains a command of its own: not covered any more
    else:
        monkeypatch.setenv("FACTORY_IMAGE_ID", "build-2")

    again = node.start(_next_run(node, monkeypatch), item_id="2")
    assert again["status"] == store.IN_REVIEW and len(node.opened) == 2
    assert len(node.downloads) == 1 and node.installs() == 2      # the link was there to follow, and the install ran all the same
    event = _setup_event("2")
    said = event["data"]["deps_cache"]
    assert (said["outcome"], said["unpack_seconds"]) == ("mismatch", 0) and said["reason"]
    assert re.fullmatch(AS_IT_WAS + r" \(the cache was for different dependencies\)" + ("; saving them to the cache" if said["saving"] else ""),
                        event["message"])
    assert all(i["ok"] and "restored" not in i for i in event["data"]["installs"])
    assert (node.work / "node_modules" / "left-pad" / "index.js").exists()
    now = node.archives()
    if changed == "the setup commands":
        assert "key" not in said and said["saving"] is False
        assert now == stored and store.get_project("demo")["deps_cache"] == record and len(node.saves) == 1
    else:
        key = depcache.plan(node.work, ["npm ci"], "detected", store.get_project("demo")).key
        assert said["key"] == key != node.key and said["saving"] is True
        fresh = store.get_project("demo")["deps_cache"]            # what the install produced is the project's cache now
        assert fresh["key"] == key and set(now) == set(stored) | {f"deps/demo/{key}/{fresh['sha256']}.tgz"}
    assert not any(path.exists() for path in node.scratch)


def test_a_cache_made_for_other_dependencies_is_not_waited_for_while_it_is_still_arriving(node, monkeypatch):
    import threading

    body = _archive({"node_modules/from-the-archive/index.js": b"module.exports = archived\n"})
    _plant(node, body, key="ab" * 20)                             # some earlier lockfile's
    go_on = threading.Event()
    link = _Link(body, hold=go_on, first=10)
    node.serve = lambda key: link
    seen, clone = {}, workspace.ensure_repo

    def cloning(*args):
        assert link.stalled.wait(30)                              # part of it has arrived, and no more will
        seen["arriving"] = node.download.exists()
        return clone(*args)

    def work():
        seen["events"] = [e["kind"] for e in store.list_events("demo", "1")]
        seen["still on its way"], seen["file"] = node.downloads[0]._thread.is_alive(), node.download.exists()
        node.write(RIGHT)

    monkeypatch.setattr(workspace, "ensure_repo", cloning)
    try:
        item = node.start([work, lambda: "Fixed add()."])
        # The run installed, took its baseline and did its work with the transfer still open. The file was gone by then.
        assert seen == {"arriving": True, "events": seen["events"], "still on its way": True, "file": False}
        assert "baseline" in seen["events"] and node.installs() == 1
        assert item["status"] == store.IN_REVIEW and len(node.opened) == 1
        said = _setup_event()["data"]["deps_cache"]
        assert (said["key"], said["outcome"], said["saving"]) == (node.key, "mismatch", True)
        assert node.downloads[0]._thread.is_alive() and not node.download.exists()
    finally:
        go_on.set()
    node.downloads[0]._thread.join(30)
    assert not node.downloads[0]._thread.is_alive() and not node.download.exists()     # what came later went nowhere
    assert sorted(p.name for p in (node.work / "node_modules").iterdir()) == ["left-pad"]
    assert node.archives() and store.get_project("demo")["deps_cache"]["key"] == node.key
    assert not any(path.exists() for path in node.scratch)


@pytest.mark.parametrize("problem", ["the object is gone", "the link has expired", "the bytes are not the ones recorded",
                                     "the archive does not unpack", "unpacking stops half-way and cleans nothing up",
                                     "the download does not finish in time"])
def test_a_cache_that_cannot_be_restored_ends_in_a_normal_install_and_a_fresh_archive(node, monkeypatch, capsys, problem):
    import threading

    from agent import depcache

    good = _archive({"node_modules/from-the-archive/index.js": b"module.exports = archived\n"})
    go_on = threading.Event()
    if problem == "the object is gone":                           # expired from the bucket, with the record still there
        planted, reason = _plant(node, good, stored=False), "HTTP 404"
    elif problem == "the link has expired":
        planted, reason = _plant(node, good), "HTTP 403"

        def expired(key):
            raise _refused(403)

        node.serve = expired
    elif problem == "the bytes are not the ones recorded":
        planted, reason = _plant(node, b"something else entirely", sha256="ab" * 32), "SHA-256"
    elif problem == "the archive does not unpack":                # after it has written part of node_modules
        planted = _plant(node, _archive({"node_modules/from-the-archive/index.js": b"module.exports = archived\n",
                                         "../outside.js": b"module.exports = escaped\n"}))
        reason = "refused archive member"
    elif problem == "unpacking stops half-way and cleans nothing up":
        planted, reason = _plant(node, good), "No space left on device"

        def full(archive, plan, sha256):
            (plan.paths["node_modules"] / "from-the-archive").mkdir(parents=True)
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(depcache, "unpack", full)
    else:
        planted, reason = _plant(node, good), "had not finished after 0.2 seconds"
        node.serve = lambda key: _Link(good, hold=go_on)
        monkeypatch.setattr(depcache, "DOWNLOAD_TIMEOUT_SECONDS", 0.2)

    try:
        item = node.start(_fixed(node))
    finally:
        go_on.set()
    # The run is the one there would have been without a cache: installed, checked before and after, published.
    assert item["status"] == store.IN_REVIEW and len(node.opened) == 1 and not item.get("error")
    assert node.installs() == 1 and "already failing: none" in _baseline("1")["message"]
    event = _setup_event()
    said = event["data"]["deps_cache"]
    assert (said["key"], said["outcome"], said["saving"]) == (node.key, "error", True) and reason in said["reason"]
    assert "X-Amz-" not in said["reason"] and len(said["reason"]) <= 300
    # The history says it installed, and why the cache it was offered went unused: the start of that reason.
    assert re.fullmatch(AS_IT_WAS + r" \(the cache could not be used: (.+)\); saving them to the cache", event["message"])
    assert f"(the cache could not be used: {said['reason'][:60]}" in event["message"] and "X-Amz-" not in event["message"]
    assert event["data"]["installs"][0]["ok"] and "restored" not in event["data"]["installs"][0]
    assert f"[factory] dependency cache not restored, installing as usual: {said['reason']}" in capsys.readouterr().out
    # Nothing of the archive is in node_modules, or anywhere else.
    assert sorted(p.name for p in (node.work / "node_modules").iterdir()) == ["left-pad"]
    assert not (node.work.parent / "outside.js").exists() and not (node.work / "outside.js").exists()
    # What this run installed replaces the record that could not be used.
    stored, record = node.archives(), store.get_project("demo")["deps_cache"]
    assert record["key"] == node.key and record["sha256"] != planted["sha256"]
    assert _members(stored[f"deps/demo/{node.key}/{record['sha256']}.tgz"]) == {"node_modules/left-pad/index.js": b"module.exports = pad\n"}
    assert not any(path.exists() for path in node.scratch)


@pytest.mark.parametrize("branch", ["has another lockfile", "has the base branch's dependencies"])
def test_a_rework_restores_the_cache_only_when_its_own_checkout_needs_exactly_that(node, monkeypatch, branch):
    import shutil

    def first():
        if branch == "has another lockfile":
            (node.work / "package-lock.json").write_text(OTHER_LOCKFILE)
            _git(node.work, "add", "-A")
        node.write(RIGHT, "fix add")

    item = node.start([first, lambda: "Fixed add()."])
    assert item["status"] == store.IN_REVIEW
    stored, record = node.archives(), store.get_project("demo")["deps_cache"]
    assert record["key"] == node.key                              # what main installs: saved before the agent's change

    shutil.rmtree(node.work)                                      # a fresh sandbox, which checks the branch out
    monkeypatch.setattr(factory_run, "repo_ready", False)
    assert sync.rework(store.get_project("demo"), item, "desktop app", "Name the arguments x and y.")
    again = node.start([lambda: node.write("def add(x, y):\n    return x + y\n", "rename"), lambda: "Renamed."])
    assert again["status"] == store.IN_REVIEW and "This is a rework." in node.agent.prompts[0]
    (said,) = [e["data"]["deps_cache"] for e in _events("setup") if e["data"]["deps_cache"]["outcome"] != "none"]
    assert len(node.downloads) == 1 and said["saving"] is False
    if branch == "has another lockfile":
        # The key is the branch's own, so the base branch's node_modules is not what it gets: it installs.
        assert said["outcome"] == "mismatch" and said["key"] != node.key and node.installs() == 2
    else:
        assert said["outcome"] == "hit" and said["key"] == node.key and node.installs() == 1
    assert (node.work / "node_modules" / "left-pad" / "index.js").read_text() == "module.exports = pad\n"
    # Either way the project's cache is still the base branch's.
    assert len(node.saves) == 1 and node.archives() == stored and store.get_project("demo")["deps_cache"] == record
    assert not any(path.exists() for path in node.scratch)


# ---- what the `setup` history entry says about it ----------------------------

def _install(command="npm ci", seconds=12.4, ok=True):
    return {"command": command, "seconds": seconds, "ok": ok}


def _skipped(command="npm ci"):
    return {"command": command, "seconds": 0, "ok": True, "restored": True}


def _said(outcome="none", saving=False, reason="", download=0.0, wait=0.0, unpack=0.0, key="k" * 40):
    return {"key": key, "outcome": outcome, "reason": reason, "download_seconds": download, "wait_seconds": wait,
            "unpack_seconds": unpack, "saving": saving}


@pytest.mark.parametrize("deps_cache", [None, _said(), _said(key=None)], ids=["the setting is off", "nothing to restore, nothing saved", "not covered"])
def test_without_a_cache_the_setup_message_is_what_it_always_was(deps_cache):
    assert factory_run.setup_message(3.2, [_install()], deps_cache) == "cloned in 3s; dependencies installed in 12s"
    assert factory_run.setup_message(3.2, [_install(), _install("pip install -q -e .", 4.0)], deps_cache) == "cloned in 3s; dependencies installed in 16s"
    assert factory_run.setup_message(0.4, [], deps_cache) == "cloned in 0s; dependencies installed in 0s"
    assert (factory_run.setup_message(3.2, [_install(ok=False), _install("pip install -q -e .", 4.0)], deps_cache)
            == "cloned in 3s; dependencies installed in 16s (1 of 2 commands failed)")


def test_a_first_run_says_it_installed_and_is_saving_what_it_installed():
    assert (factory_run.setup_message(3.2, [_install()], _said(saving=True))
            == "cloned in 3s; dependencies installed in 12s; saving them to the cache")


def test_a_hit_says_restored_with_what_the_run_waited_for_and_the_downloads_own_time_beside_it():
    # The download took 5 s, 4 of them while the clone was going: the run waited 1.2 s for it, then 2 s for the unpack.
    hit = _said("hit", download=5.1, wait=1.2, unpack=2.0)
    assert (factory_run.setup_message(3.2, [_skipped()], hit)
            == "cloned in 3s; dependencies restored from the cache in 3s (download 5s, unpack 2s)")
    # Python, whose installs still run and are served from the restored installer cache.
    assert (factory_run.setup_message(3.2, [_install("uv pip install -q -e .", 4.0), _install("pip install -q pytest", 0.6)], hit)
            == "cloned in 3s; dependencies restored from the cache in 3s (download 5s, unpack 2s), then installed in 5s")
    # A repository with both: the Node install is skipped, the Python one is the time given.
    mixed = [_skipped(), _install("uv pip install -q -e .", 4.0)]
    assert (factory_run.setup_message(3.2, mixed, hit)
            == "cloned in 3s; dependencies restored from the cache in 3s (download 5s, unpack 2s), then installed in 4s")
    mixed[1]["ok"] = False
    assert factory_run.setup_message(3.2, mixed, hit).endswith(", then installed in 4s (1 of 2 commands failed)")


def test_a_cache_for_other_dependencies_says_installed_and_why_the_cache_was_not_used():
    mismatch = _said("mismatch", reason="the project's cache is for other dependencies", download=0.3)
    assert (factory_run.setup_message(3.2, [_install()], mismatch)
            == "cloned in 3s; dependencies installed in 12s (the cache was for different dependencies)")
    assert (factory_run.setup_message(3.2, [_install()], {**mismatch, "saving": True})
            == "cloned in 3s; dependencies installed in 12s (the cache was for different dependencies); saving them to the cache")
    assert (factory_run.setup_message(3.2, [_install(ok=False)], mismatch)
            == "cloned in 3s; dependencies installed in 12s (the cache was for different dependencies) (1 of 1 commands failed)")


def test_a_cache_that_could_not_be_used_says_installed_and_the_reason_cut_short():
    error = _said("error", saving=True, reason="the dependency cache was not downloaded: HTTP 403", download=0.2, wait=0.1)
    assert (factory_run.setup_message(3.2, [_install()], error)
            == "cloned in 3s; dependencies installed in 12s (the cache could not be used: the dependency cache was not downloaded: HTTP 403)"
               "; saving them to the cache")
    long = "what was downloaded is not the archive the project records:\n  its SHA-256 is " + "ab" * 32
    message = factory_run.setup_message(3.2, [_install()], {**error, "reason": long, "saving": False})
    start, _, reason = message.partition(" (the cache could not be used: ")
    assert start == "cloned in 3s; dependencies installed in 12s" and "\n" not in message
    assert reason.startswith("what was downloaded is not the archive the project records: its SHA-256 is abab") and reason.endswith("…)")
    assert len(reason) == factory_run.SETUP_REASON_CHARS + 1                   # and the closing bracket
    assert factory_run.setup_message(3.2, [_install()], {**error, "reason": "", "saving": False}).endswith("(the cache could not be used: no reason was recorded)")
