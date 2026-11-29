"""The quality gate: run the repo's compiler, linter and tests, and turn any
failure into a report the agent can act on.

This is the factory's self-correction loop. The harness (not the model) runs
the checks, keeps stdout and stderr apart, and hands a failing check's
output straight back to the agent as its next message. Code only leaves the
sandbox once every check passes.

Where the checks come from, first match wins:
    1. the project's config in the factory  ({"setup": [...], "checks": [...]}); setup alone adds to 3
    2. `.cloudagent/factory.json` in the repo (same shape)
    3. detection from the repo's manifests (package.json, pyproject.toml, ...)
"""

import json
import os
import re
import shutil
import signal
import subprocess
import time
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path

CONFIG_FILE = ".cloudagent/factory.json"
DEV_EXTRAS = {"dev", "develop", "development", "test", "tests", "testing", "lint", "ci"}
SETUP_TIMEOUT_SECONDS = 1200
# Enough of each stream for the agent to find the error without flooding its context.
MAX_STREAM_CHARS = 6000


@dataclass
class Check:
    name: str
    command: str


@dataclass
class CheckResult:
    name: str
    command: str
    exit_code: int
    stdout: str
    stderr: str
    seconds: float
    timed_out: bool = False
    reused: bool = False       # taken from an earlier run on the same code (agent/baseline.py), not run this time.
                               # Only that: a gate that used the agent's own run_checks says so on its `checks` event

    @property
    def passed(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    @property
    def unavailable(self) -> bool:
        """The tool itself isn't installed in the sandbox image (exit 127).
        That's a gap in the image, not something the agent broke."""
        return self.exit_code == 127 and not self.timed_out

    def summary(self) -> dict:
        return {**{k: v for k, v in asdict(self).items() if k not in ("stdout", "stderr")}, "passed": self.passed}


def run(command: str, cwd: Path, timeout: int, name: str = "") -> CheckResult:
    """Run one command, capturing stdout and stderr separately. On timeout the
    whole process group is killed, so a stuck test runner doesn't linger."""
    started = time.time()
    proc = subprocess.Popen(
        ["bash", "-lc", command], cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        errors="replace", start_new_session=True, env={**os.environ, "CI": "true", "NO_COLOR": "1", "TERM": "dumb"},
    )
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        stdout, stderr = proc.communicate()
    return CheckResult(name or command, command, proc.returncode if proc.returncode is not None else -1,
                       stdout or "", stderr or "", round(time.time() - started, 1), timed_out)


# ---- which checks to run ---------------------------------------------------

def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def _node(root: Path) -> tuple[list[str], list[Check]]:
    try:
        package = json.loads(_read(root / "package.json"))
    except ValueError:
        return [], []
    if (root / "pnpm-lock.yaml").exists():
        pm, install = "pnpm", "pnpm install --frozen-lockfile"
    elif (root / "yarn.lock").exists():
        pm, install = "yarn", "yarn install --frozen-lockfile"
    elif (root / "package-lock.json").exists():
        pm, install = "npm", "npm ci"
    else:
        pm, install = "npm", "npm install"
    scripts = package.get("scripts") or {}
    checks = []
    if "lint" in scripts:
        checks.append(Check("lint", f"{pm} run lint"))
    typecheck = next((s for s in ("typecheck", "type-check", "check-types", "tsc") if s in scripts), None)
    deps = {**(package.get("dependencies") or {}), **(package.get("devDependencies") or {})}
    if typecheck:
        checks.append(Check("typecheck", f"{pm} run {typecheck}"))
    elif (root / "tsconfig.json").exists() and "typescript" in deps:
        checks.append(Check("typecheck", "npx tsc --noEmit"))
    if "build" in scripts:
        checks.append(Check("build", f"{pm} run build"))
    if "test" in scripts and "no test specified" not in scripts["test"]:
        checks.append(Check("test", f"{pm} test"))
    return [install], checks


def _pip(what: str) -> str:
    """The command that installs `what` (pip's own arguments) into the sandbox's Python. With uv in the
    image it goes first: it resolves, downloads and builds several times faster, and this runs at the
    start of every task. pip stays as the fallback for the odd project uv won't install."""
    if shutil.which("uv"):
        return f"uv pip install -q {what} || pip install -q {what}"
    return f"pip install -q {what}"


def _python(root: Path) -> tuple[list[str], list[Check]]:
    pyproject = _read(root / "pyproject.toml")
    setup_cfg = _read(root / "setup.cfg")
    setup = []
    for name in ("requirements.txt", "requirements-dev.txt", "dev-requirements.txt"):
        if (root / name).exists():
            setup.append(_pip(f"-r {name}"))
    extras, groups = _test_extras(pyproject)
    if "[build-system]" in pyproject or (root / "setup.py").exists():
        # With the extras the tests need (pytest, mocks, linters): the checks run them, so they have to be there.
        setup.append(_pip(f"-e '.[{','.join(extras)}]'" if extras else "-e ."))
    setup += [_pip(f"--group {group}") for group in groups]
    # Byte-compiling is Python's "does it even parse" check; it catches syntax
    # errors in files no test imports.
    checks = [Check("compile", "git ls-files -z '*.py' | xargs -0 -r python -m py_compile")]
    if "[tool.ruff" in pyproject or (root / "ruff.toml").exists() or (root / ".ruff.toml").exists():
        checks.append(Check("lint", "ruff check ."))
    elif (root / ".flake8").exists() or "[flake8]" in setup_cfg:
        checks.append(Check("lint", "python -m flake8"))
    if "[tool.mypy" in pyproject or (root / "mypy.ini").exists() or "[mypy]" in setup_cfg:
        checks.append(Check("typecheck", "python -m mypy ."))
    has_tests = any((root / d).is_dir() for d in ("tests", "test")) or "[tool.pytest" in pyproject \
        or (root / "pytest.ini").exists() or (root / "conftest.py").exists()
    if has_tests:
        checks.append(Check("test", "python -m pytest -q"))
        # A repo that lists pytest nowhere still needs it for the check the factory chose to run.
        setup.append("python -c 'import pytest' 2>/dev/null || " + _pip("pytest"))
    return setup, checks


def _test_extras(pyproject: str) -> tuple[list[str], list[str]]:
    """The optional-dependency extras and dependency groups (PEP 735) that hold a Python
    project's test and lint tools, by their conventional names."""
    try:
        data = tomllib.loads(pyproject)
    except tomllib.TOMLDecodeError:
        return [], []
    optional = (data.get("project") or {}).get("optional-dependencies") or {}
    groups = data.get("dependency-groups") or {}
    return ([name for name in optional if name.lower() in DEV_EXTRAS],
            [name for name in groups if name.lower() in DEV_EXTRAS])


def _makefile_targets(root: Path) -> list[Check]:
    targets = set(re.findall(r"^([A-Za-z0-9_-]+):", _read(root / "Makefile"), flags=re.MULTILINE))
    return [Check(t, f"make {t}") for t in ("lint", "check", "build", "test") if t in targets]


def detect(root: Path) -> tuple[list[str], list[Check]]:
    """Setup commands and checks inferred from what's in the repo."""
    setup: list[str] = []
    checks: list[Check] = []
    if (root / "package.json").exists():
        s, c = _node(root)
        setup, checks = setup + s, checks + c
    if any((root / f).exists() for f in ("pyproject.toml", "setup.py", "requirements.txt", "setup.cfg")):
        s, c = _python(root)
        setup, checks = setup + s, checks + c
    if (root / "go.mod").exists():
        checks += [Check("build", "go build ./..."), Check("vet", "go vet ./..."), Check("test", "go test ./...")]
    if (root / "Cargo.toml").exists():
        checks += [Check("build", "cargo check --all-targets"), Check("test", "cargo test")]
    if not checks:
        checks = _makefile_targets(root)
    # Two ecosystems in one repo can both produce e.g. "test"; keep names unique.
    seen: dict[str, int] = {}
    for check in checks:
        seen[check.name] = seen.get(check.name, 0) + 1
        if seen[check.name] > 1:
            check.name = f"{check.name}-{seen[check.name]}"
    return setup, checks


def _from_config(data: dict) -> tuple[list[str], list[Check]] | None:
    raw = data.get("checks")
    if not isinstance(raw, list):
        return None
    checks = [Check(str(c.get("name") or c["command"]), str(c["command"])) for c in raw
              if isinstance(c, dict) and c.get("command")]
    setup = [str(s) for s in data.get("setup") or [] if isinstance(s, str)]
    return setup, checks


def load(root: Path, project: dict | None = None) -> tuple[list[str], list[Check], str]:
    """Returns (setup commands, checks, where they came from)."""
    configured = _from_config(project or {})
    if configured is not None:
        return (*configured, "project config")
    try:
        in_repo = _from_config(json.loads(_read(root / CONFIG_FILE) or "{}"))
    except ValueError:
        in_repo = None
    if in_repo is not None:
        return (*in_repo, CONFIG_FILE)
    # Setup commands given without checks add to what detection installs: the usual way to supply
    # the one thing the sandbox is missing without having to spell out every check.
    setup, found = detect(root)
    extra = [str(s) for s in (project or {}).get("setup") or [] if isinstance(s, str)]
    return setup + [s for s in extra if s not in setup], found, "detected"


def run_all(checks: list[Check], root: Path, timeout: int) -> list[CheckResult]:
    return [run(c.command, root, timeout, c.name) for c in checks]


# ---- reporting failures back to the agent ----------------------------------

def _clip(text: str, limit: int = MAX_STREAM_CHARS) -> str:
    """Keep the start and the end: compilers print the first error at the
    top, test runners print their summary at the bottom."""
    text = text.strip()
    if len(text) <= limit:
        return text
    head = limit // 3
    return f"{text[:head]}\n... [{len(text) - limit} characters omitted] ...\n{text[-(limit - head):]}"


def failure_report(results: list[CheckResult], baseline_failing: set[str] = frozenset()) -> str:
    """The message sent back to the agent: for each failing check, its
    command, exit status, stderr and stdout."""
    sections = []
    for r in results:
        if r.passed or r.unavailable or r.name in baseline_failing:
            continue
        status = f"timed out after {r.seconds:.0f}s" if r.timed_out else f"exit code {r.exit_code}"
        section = [f"## {r.name} failed ({status})", f"$ {r.command}"]
        if r.stderr.strip():
            section += ["--- stderr ---", _clip(r.stderr)]
        if r.stdout.strip():
            section += ["--- stdout ---", _clip(r.stdout)]
        if not r.stderr.strip() and not r.stdout.strip():
            section.append("(the command printed nothing)")
        sections.append("\n".join(section))
    return "\n\n".join(sections)


def blocking_failures(results: list[CheckResult], baseline_failing: set[str] = frozenset()) -> list[CheckResult]:
    """Failures the agent is responsible for: not already failing before it
    started, and not caused by a tool missing from the sandbox image."""
    return [r for r in results if not r.passed and not r.unavailable and r.name not in baseline_failing]


def markdown_table(results: list[CheckResult], baseline_failing: set[str] = frozenset()) -> str:
    rows = ["| Check | Result | Time |", "| --- | --- | --- |"]
    for r in results:
        if r.passed:
            outcome = "passed"
        elif r.unavailable:
            outcome = "skipped (tool not installed in the sandbox)"
        elif r.name in baseline_failing:
            outcome = "failing before this change (not caused by it)"
        else:
            outcome = "failed"
        rows.append(f"| `{r.command}` | {outcome} | {r.seconds:.0f}s |")
    return "\n".join(rows)
