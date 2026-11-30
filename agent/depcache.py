"""The dependency cache: which installs can be reused between runs, and under which key.

Every run installs the project's dependencies into a fresh sandbox before anything else happens
(the setup commands from `checks.load`). What that produces depends only on the manifests, the
commands and the sandbox they run in, so it can be kept in S3 under a key made from exactly those
and unpacked by a later run with the same key. This module is the part without side effects: it
decides whether a checkout's setup is covered, which directories hold the result, and the key.
Storing and restoring are not here.

    cached   Node: the root `node_modules`, for `npm ci` and `pnpm install --frozen-lockfile`.
             After a restore the install need not run.
             Python: the installers' download-and-build caches (uv's and pip's), not the packages.
             They go into the image's own Python (`UV_SYSTEM_PYTHON=1`, no virtualenv), and
             site-packages there is not something to overwrite from an archive. So the install
             commands still run after a restore, and are served from the cache.
    key      a format version, the sandbox image's id, the setup commands in order, and the name
             and content hash of each file that determines the result (the manifests and the
             lockfile, as they are in the working tree). Any of them changing is a different key,
             so nothing is ever invalidated: an entry is simply not found again.
    covered  only a setup the factory generated itself (`checks.detect`), recognised by its text.
             A project with any setup command of its own is not cached: nothing is known about
             what such a command writes. Neither are `yarn`, `npm install` without a lockfile
             (the result isn't determined by the files), or Node workspaces (nested
             `node_modules` are not handled).

Best effort throughout. Without an image id (an older deployment), or for a setup that isn't
covered, `plan` returns None and the installs just run, as they did before there was a cache.
"""

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

VERSION = 1               # of what an archive holds and how the key is made: change it and every old entry is never found again

# The Node installs whose result is the lockfile's and nothing else's, and the lockfile each reads.
_NODE_INSTALLS = {"npm ci": "package-lock.json", "pnpm install --frozen-lockfile": "pnpm-lock.yaml"}
_PYTHON_FILES = ("requirements.txt", "requirements-dev.txt", "dev-requirements.txt", "pyproject.toml", "setup.py", "setup.cfg",
                 "uv.lock")

# The Python installs `checks._python` writes, argument for argument. Deliberately not "anything that
# starts with pip install": a command a project wrote may go on to do anything.
_NAME = r"[A-Za-z0-9_.-]+"
_WHAT = (r"-r (?:requirements|requirements-dev|dev-requirements)\.txt"
         rf"|-e \.|-e '\.\[{_NAME}(?:,{_NAME})*\]'|--group {_NAME}")
_PYTEST_GUARD = "python -c 'import pytest' 2>/dev/null || "
_PIP = "pip install -q "


@dataclass
class Plan:
    """What to cache for one checkout."""
    key: str
    paths: dict[str, Path]       # an archive's top-level name -> the directory on disk it holds
    skip_on_hit: list[str]       # setup commands that need not run after a restore


def uv_cache_dir() -> Path:
    """Where uv keeps what it downloaded and built."""
    return _cache_dir("UV_CACHE_DIR", "uv")


def pip_cache_dir() -> Path:
    """Where pip keeps what it downloaded and built."""
    return _cache_dir("PIP_CACHE_DIR", "pip")


def _cache_dir(variable: str, name: str) -> Path:
    given = os.environ.get(variable, "").strip()
    return Path(given).expanduser() if given else Path.home() / ".cache" / name


def _installers(command: str) -> list[str] | None:
    """The installers ("uv", "pip") a detected Python install runs, or None when `command` isn't one."""
    install = command.removeprefix(_PYTEST_GUARD)
    what = "pytest" if install != command else _WHAT
    if re.fullmatch(rf"{re.escape(_PIP)}(?:{what})", install):
        return ["pip"]
    if re.fullmatch(rf"uv {re.escape(_PIP)}({what}) \|\| {re.escape(_PIP)}\1", install):
        return ["uv", "pip"]
    return None


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _is_workspace(root: Path) -> bool:
    """Whether packages under `root` get a `node_modules` of their own. Unreadable counts as yes."""
    if (root / "pnpm-workspace.yaml").exists():
        return True
    try:
        package = json.loads((root / "package.json").read_text(errors="replace"))
    except (OSError, ValueError):
        return True
    return not isinstance(package, dict) or "workspaces" in package


def plan(root: Path, setup: list[str], source: str, project: dict | None = None) -> Plan | None:
    """What to cache for the checkout at `root`, or None when its setup isn't covered.

    `setup` and `source` are what `checks.load(root, project)` returned."""
    image = os.environ.get("FACTORY_IMAGE_ID", "").strip()
    # Not detected is a project's own commands throughout; detected with `setup` in the project's
    # config is the detected installs plus the project's own, even when one reads like ours.
    if not image or source != "detected" or (project or {}).get("setup"):
        return None
    node, installers = [], set()
    for command in setup:
        if command in _NODE_INSTALLS:
            node.append(command)
            continue
        used = _installers(command)
        if used is None:
            return None
        installers.update(used)

    paths: dict[str, Path] = {}
    names: list[str] = []
    if node:
        # One install, of a package that is there with its lockfile and has no packages below it.
        lockfile = _NODE_INSTALLS[node[0]]
        if len(node) > 1 or not (root / lockfile).is_file() or _is_workspace(root):
            return None
        paths["node_modules"] = root / "node_modules"
        names += ["package.json", lockfile, ".npmrc"]
    if "uv" in installers:
        paths["uv-cache"] = uv_cache_dir()
    if "pip" in installers:
        paths["pip-cache"] = pip_cache_dir()
    if installers:
        names += _PYTHON_FILES
    if not paths:
        return None

    files = [[name, digest] for name in names if (digest := _digest(root / name))]
    parts = [VERSION, image, list(setup), files]
    return Plan(hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:40], paths, list(node))
