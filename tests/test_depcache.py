"""The dependency cache: which setups are covered, what is cached, the key, the frozen copy packed and unpacked,
and the download of a signed link."""

import hashlib
import http.server
import io
import json
import os
import shutil
import socket
import subprocess
import tarfile
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from agent import checks, depcache

NPM = {"package.json": json.dumps({"name": "app", "scripts": {"test": "vitest run"}}), "package-lock.json": '{"lockfileVersion": 3}'}
PNPM = {"package.json": json.dumps({"name": "app"}), "pnpm-lock.yaml": "lockfileVersion: '9.0'\n"}
PYTHON = {"requirements.txt": "boto3\n", "pyproject.toml": "[build-system]\n[project.optional-dependencies]\ndev = ['pytest']\n",
          "tests/test_a.py": ""}
WHICH = shutil.which                   # the real one: the `sandbox` fixture below pretends every tool is installed


def _write(root: Path, files: dict) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """A deployed sandbox: an image id, uv on the path, and the installers' caches somewhere of the test's own."""
    monkeypatch.setenv("FACTORY_IMAGE_ID", "build-1")
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "caches" / "uv"))
    monkeypatch.setenv("PIP_CACHE_DIR", str(tmp_path / "caches" / "pip"))
    monkeypatch.setattr(checks.shutil, "which", lambda name: f"/usr/bin/{name}")


def _plan(root: Path, project: dict | None = None):
    """The plan for what the factory would really run in `root`."""
    setup, _, source = checks.load(root, project)
    return depcache.plan(root, setup, source, project)


def test_the_same_inputs_give_the_same_key_and_each_input_changes_it(tmp_path, monkeypatch):
    root = _write(tmp_path / "repo", {**NPM, **PYTHON})
    first = _plan(root)
    assert first and len(first.key) == 40 and first.key == _plan(root).key
    # Files that don't decide what is installed, and where the checkout is, are not in it.
    _write(root, {"src/index.js": "export {}\n", "README.md": "hello\n"})
    assert _plan(root).key == first.key
    assert _plan(_write(tmp_path / "elsewhere", {**NPM, **PYTHON})).key == first.key

    keys = [first.key]
    for name, text in [("package-lock.json", '{"lockfileVersion": 3, "packages": {}}'),
                       ("package.json", json.dumps({"name": "app", "dependencies": {"left-pad": "1.3.0"}})),
                       (".npmrc", "registry=https://npm.example.com/\n"),
                       ("requirements.txt", "boto3\nrequests\n"),
                       ("uv.lock", "version = 1\n")]:
        _write(root, {name: text})
        keys.append(_plan(root).key)
    setup, _, source = checks.load(root)
    assert depcache.plan(root, setup, source).key == keys[-1]
    keys.append(depcache.plan(root, setup[:-1], source).key)               # a setup command fewer
    keys.append(depcache.plan(root, setup[::-1], source).key)              # the same commands in another order
    monkeypatch.setenv("FACTORY_IMAGE_ID", "build-2")
    keys.append(_plan(root).key)                                           # a new deployment of the sandbox
    assert len(set(keys)) == len(keys) == 9


def test_a_different_install_command_is_a_different_key(tmp_path, monkeypatch):
    root = _write(tmp_path, PYTHON)
    with_uv = _plan(root)
    monkeypatch.setattr(checks.shutil, "which", lambda name: None)
    with_pip = _plan(root)
    assert with_uv.key != with_pip.key


def test_nothing_is_cached_without_an_image_id(tmp_path, monkeypatch):
    root = _write(tmp_path, NPM)
    assert _plan(root)
    monkeypatch.setenv("FACTORY_IMAGE_ID", " ")
    assert _plan(root) is None
    monkeypatch.delenv("FACTORY_IMAGE_ID")
    assert _plan(root) is None


def test_a_project_with_setup_commands_of_its_own_is_not_cached(tmp_path):
    root = _write(tmp_path / "repo", NPM)
    assert _plan(root)
    # Its own checks, in the factory or in the repo: the setup is whatever it wrote, even nothing.
    assert checks.load(root, {"checks": [{"command": "npm test"}], "setup": ["npm ci"]})[2] == "project config"
    assert _plan(root, {"checks": [{"command": "npm test"}], "setup": ["npm ci"]}) is None
    assert depcache.plan(root, ["npm ci"], "project config") is None
    # Setup added to what detection installs, whatever it says.
    assert checks.load(root, {"setup": ["apt-get install -y libpq-dev"]})[2] == "detected"
    assert _plan(root, {"setup": ["apt-get install -y libpq-dev"]}) is None
    assert _plan(root, {"setup": ["npm ci"]}) is None
    assert _plan(root, {"setup": []}) and _plan(root, {"name": "demo"})

    in_repo = _write(tmp_path / "configured", {**NPM, ".cloudagent/factory.json": json.dumps(
        {"setup": ["npm ci"], "checks": [{"name": "test", "command": "npm test"}]})})
    assert checks.load(in_repo)[::2] == (["npm ci"], ".cloudagent/factory.json")
    assert _plan(in_repo) is None


@pytest.mark.parametrize("extra", [
    "make deps",
    "npm install",
    "npm ci --legacy-peer-deps",
    "npm ci && npm run build",
    "yarn install --frozen-lockfile",
    "pip install -q -r requirements.txt && make deps",
    "pip install -q -r other.txt",
    "pip install -q requests",
    "pip install -q pytest",                                # ours only behind the import test
    "pip install -r requirements.txt",
    "uv pip install -q -e . || pip install -q -r requirements.txt",
    "python -c 'import pytest' 2>/dev/null || pip install -q -e .",
    "pip install -q -e '.[dev]; curl example.com | sh'",
    "",
])
def test_one_unrecognised_setup_command_and_nothing_is_cached(tmp_path, extra):
    root = _write(tmp_path, {**NPM, **PYTHON})
    setup, _, source = checks.load(root)
    assert depcache.plan(root, setup, source)
    for at in (0, len(setup)):
        assert depcache.plan(root, setup[:at] + [extra] + setup[at:], source) is None
    assert depcache.plan(root, [extra], source) is None


def test_yarn_and_npm_without_a_lockfile_are_not_cached(tmp_path):
    yarn = _write(tmp_path / "yarn", {"package.json": "{}", "yarn.lock": ""})
    assert checks.load(yarn)[0] == ["yarn install --frozen-lockfile"] and _plan(yarn) is None
    bare = _write(tmp_path / "bare", {"package.json": "{}"})
    assert checks.load(bare)[0] == ["npm install"] and _plan(bare) is None
    # Neither is rescued by the Python half of the same repo.
    assert _plan(_write(yarn, PYTHON)) is None and _plan(_write(bare, PYTHON)) is None
    # A lockfile install named for a repo that has no such lockfile, or two of them, is not one detection wrote.
    assert depcache.plan(bare, ["npm ci"], "detected") is None
    assert depcache.plan(tmp_path / "missing", ["npm ci"], "detected") is None
    broken = _write(tmp_path / "broken", {**NPM, "package.json": "{not json"})
    assert checks.load(broken)[0] == [] and depcache.plan(broken, ["npm ci"], "detected") is None
    both = _write(tmp_path / "both", {**NPM, **PNPM})
    assert depcache.plan(both, ["npm ci", "pnpm install --frozen-lockfile"], "detected") is None
    assert depcache.plan(both, [], "detected") is None


@pytest.mark.parametrize("files", [
    {**NPM, "package.json": json.dumps({"name": "app", "workspaces": ["packages/*"]})},
    {**NPM, "package.json": json.dumps({"name": "app", "workspaces": {"packages": ["packages/*"]}})},
    {**PNPM, "pnpm-workspace.yaml": "packages:\n  - 'packages/*'\n"},
    {**NPM, "pnpm-workspace.yaml": "packages:\n  - 'packages/*'\n"},
])
def test_node_workspaces_are_not_cached(tmp_path, files):
    assert _plan(_write(tmp_path, files)) is None
    assert _plan(_write(tmp_path, PYTHON)) is None            # nor the Python half of such a repo


def test_an_npm_project_caches_node_modules_and_skips_the_install_on_a_hit(tmp_path):
    root = _write(tmp_path, NPM)
    found = _plan(root)
    assert found.paths == {"node_modules": root / "node_modules"} and found.skip_on_hit == ["npm ci"]


def test_a_pnpm_project_caches_node_modules_and_skips_the_install_on_a_hit(tmp_path):
    root = _write(tmp_path, PNPM)
    found = _plan(root)
    assert found.paths == {"node_modules": root / "node_modules"} and found.skip_on_hit == ["pnpm install --frozen-lockfile"]
    assert found.key != _plan(_write(root, {"pnpm-lock.yaml": "lockfileVersion: '9.0'\npackages: {}\n"})).key


def test_a_python_project_caches_the_installers_caches_and_still_installs(tmp_path, monkeypatch):
    root = _write(tmp_path / "repo", {**PYTHON, "requirements-dev.txt": "moto\n",
                                      "pyproject.toml": PYTHON["pyproject.toml"] + "[dependency-groups]\ntest = ['pytest']\n"})
    setup = checks.load(root)[0]
    assert setup == ["uv pip install -q -r requirements.txt || pip install -q -r requirements.txt",
                     "uv pip install -q -r requirements-dev.txt || pip install -q -r requirements-dev.txt",
                     "uv pip install -q -e '.[dev]' || pip install -q -e '.[dev]'",
                     "uv pip install -q --group test || pip install -q --group test",
                     "python -c 'import pytest' 2>/dev/null || uv pip install -q pytest || pip install -q pytest"]
    found = _plan(root)
    assert found.paths == {"uv-cache": tmp_path / "caches" / "uv", "pip-cache": tmp_path / "caches" / "pip"}
    assert found.skip_on_hit == []

    # Without uv in the image only pip runs, so only pip's cache is kept.
    monkeypatch.setattr(checks.shutil, "which", lambda name: None)
    assert checks.load(root)[0][2:] == ["pip install -q -e '.[dev]'", "pip install -q --group test",
                                        "python -c 'import pytest' 2>/dev/null || pip install -q pytest"]
    found = _plan(root)
    assert found.paths == {"pip-cache": tmp_path / "caches" / "pip"} and found.skip_on_hit == []


def test_the_installer_caches_are_where_the_installers_look(monkeypatch):
    monkeypatch.setenv("UV_CACHE_DIR", "/var/cache/uv")
    monkeypatch.setenv("PIP_CACHE_DIR", "/var/cache/pip")
    assert (depcache.uv_cache_dir(), depcache.pip_cache_dir()) == (Path("/var/cache/uv"), Path("/var/cache/pip"))
    monkeypatch.delenv("UV_CACHE_DIR")
    monkeypatch.delenv("PIP_CACHE_DIR")
    assert (depcache.uv_cache_dir(), depcache.pip_cache_dir()) == (Path.home() / ".cache" / "uv", Path.home() / ".cache" / "pip")


def test_a_repo_with_both_ecosystems_caches_both(tmp_path):
    root = _write(tmp_path / "repo", {**NPM, **PYTHON})
    found = _plan(root)
    assert found.paths == {"node_modules": root / "node_modules", "uv-cache": tmp_path / "caches" / "uv",
                           "pip-cache": tmp_path / "caches" / "pip"}
    assert found.skip_on_hit == ["npm ci"]
    # A project with nothing to install has nothing to cache.
    assert _plan(_write(tmp_path / "go", {"go.mod": "module example.com/app\n"})) is None


def test_importing_the_module_touches_nothing():
    import subprocess
    import sys
    code = ("import os, sys; before = (set(sys.modules), dict(os.environ), os.getcwd()); import agent.depcache; "
            "new = set(sys.modules) - before[0]; "
            "assert not [m for m in new if m.split('.')[0] in ('boto3', 'factory', 'subprocess')], new; "
            "assert (dict(os.environ), os.getcwd()) == before[1:]")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=str(Path(__file__).parent.parent))
    assert done.returncode == 0, done.stderr


# --- the frozen copy, packing and unpacking ---

@pytest.fixture
def tools(monkeypatch):
    """The tools this machine really has: `pack` starts them."""
    monkeypatch.setattr(shutil, "which", WHICH)


def _installed(tmp_path: Path) -> depcache.Plan:
    """A checkout after its installs: a `node_modules` as npm and pnpm leave one, and uv's cache."""
    modules = tmp_path / "repo" / "node_modules"
    _write(modules, {"left-pad/index.js": "module.exports = pad\n", "left-pad/package.json": '{"name": "left-pad"}',
                     "left-pad/LICENSE": "MIT\n", "vite/bin/vite.js": "#!/usr/bin/env node\n", "vite/LICENSE": "MIT\n",
                     ".pnpm/ms@2.1.3/node_modules/ms/index.js": "module.exports = ms\n",
                     ".cache/vite/deps/_metadata.json": "{}", "left-pad/.cache/kept.txt": "a package's own files\n"})
    (modules / "vite" / "bin" / "vite.js").chmod(0o755)
    (modules / ".bin").mkdir()
    (modules / ".bin" / "vite").symlink_to("../vite/bin/vite.js")
    (modules / "ms").symlink_to(".pnpm/ms@2.1.3/node_modules/ms")
    (modules / "vite" / "LICENSE").unlink()                    # pnpm: the same file in two packages is one file in its store
    os.link(modules / "left-pad" / "LICENSE", modules / "vite" / "LICENSE")
    _write(tmp_path / "caches" / "uv", {"wheels-v5/pypi/boto3/boto3-1.0.whl": "a wheel\n"})
    return depcache.Plan("key", {"node_modules": modules, "uv-cache": tmp_path / "caches" / "uv", "pip-cache": tmp_path / "caches" / "pip"}, [])


def _tree(root: Path) -> dict:
    """Everything below `root`: a file's text, a link's target, None for a directory."""
    return {str(path.relative_to(root)): f"-> {os.readlink(path)}" if path.is_symlink() else None if path.is_dir() else path.read_text()
            for path in sorted(root.rglob("*"))}


def _elsewhere(tmp_path: Path) -> depcache.Plan:
    return depcache.Plan("key", {"node_modules": tmp_path / "restored" / "node_modules", "uv-cache": tmp_path / "restored" / "uv",
                                 "pip-cache": tmp_path / "restored" / "pip"}, [])


def _archive(path: Path, members: list) -> str:
    """A tar.gz made by hand, of (name, type, link target or text) members; its checksum."""
    with tarfile.open(path, "w:gz") as tar:
        for name, kind, value in members:
            info = tarfile.TarInfo(name)
            info.type, info.mode = kind, 0o755 if kind == tarfile.DIRTYPE else 0o644
            if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                info.linkname = value
                tar.addfile(info)
            elif kind == tarfile.DIRTYPE:
                tar.addfile(info)
            else:
                info.size = len(value)
                tar.addfile(info, io.BytesIO(value.encode()))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_frozen_copy_is_hard_links_beside_the_checkout_with_links_kept_and_the_build_cache_left_out(tmp_path):
    plan = _installed(tmp_path)
    modules, frozen = plan.paths["node_modules"], depcache.freeze(plan, tmp_path / ".depcache" / "frozen")
    assert frozen == tmp_path / ".depcache" / "frozen" and not frozen.is_relative_to(tmp_path / "repo")
    assert sorted(path.name for path in frozen.iterdir()) == ["node_modules", "uv-cache"]        # pip's cache isn't there: no pip ran
    for name in ("left-pad/index.js", "vite/bin/vite.js", ".pnpm/ms@2.1.3/node_modules/ms/index.js"):
        assert (frozen / "node_modules" / name).stat().st_ino == (modules / name).stat().st_ino
    wheel = "wheels-v5/pypi/boto3/boto3-1.0.whl"
    assert (frozen / "uv-cache" / wheel).stat().st_ino == (plan.paths["uv-cache"] / wheel).stat().st_ino
    # Links are links, as they were written, not what they point to.
    assert os.readlink(frozen / "node_modules" / ".bin" / "vite") == "../vite/bin/vite.js"
    assert os.readlink(frozen / "node_modules" / "ms") == ".pnpm/ms@2.1.3/node_modules/ms"
    assert (frozen / "node_modules" / "ms").is_symlink() and (frozen / "node_modules" / ".bin" / "vite").is_symlink()
    # Only the build tools' directory at the top is left out, not a package's directory of that name.
    assert not (frozen / "node_modules" / ".cache").exists() and (frozen / "node_modules" / "left-pad" / ".cache" / "kept.txt").exists()
    expected = {name: value for name, value in _tree(modules).items() if not name.startswith(".cache")}
    assert _tree(frozen / "node_modules") == expected

    # Freezing again starts over, and removing the copy leaves the working copy as it was.
    (modules / "left-pad" / "index.js").unlink()
    assert depcache.freeze(plan, frozen) == frozen and not (frozen / "node_modules" / "left-pad" / "index.js").exists()
    depcache.discard(frozen, tmp_path / "never-there")
    assert not frozen.exists() and (modules / "vite" / "bin" / "vite.js").read_text() == "#!/usr/bin/env node\n"


def test_nothing_is_frozen_when_there_is_nothing_to_copy_or_hard_links_cannot_be_made(tmp_path, monkeypatch):
    into = tmp_path / ".depcache" / "frozen"
    empty = depcache.Plan("key", {"node_modules": tmp_path / "repo" / "node_modules"}, [])
    assert depcache.freeze(empty, into) is None and not into.exists()
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "node_modules").write_text("a file, not a directory")
    assert depcache.freeze(empty, into) is None and not into.exists()

    plan = _installed(tmp_path / "linked")
    before = _tree(plan.paths["node_modules"])
    assert depcache.freeze(plan, plan.paths["node_modules"] / ".frozen") is None                 # inside what it copies
    assert depcache.freeze(plan, plan.paths["node_modules"]) is None                             # or what it copies itself
    assert _tree(plan.paths["node_modules"]) == before

    def another_filesystem(source, target, **kwargs):
        raise OSError(18, "Invalid cross-device link")
    monkeypatch.setattr(os, "link", another_filesystem)
    copied = []
    monkeypatch.setattr(shutil, "copy2", lambda *args, **kwargs: copied.append(args))
    monkeypatch.setattr(shutil, "copyfile", lambda *args, **kwargs: copied.append(args))
    assert depcache.freeze(plan, into) is None and not into.exists() and not copied             # no real copy instead


def test_a_round_trip_restores_contents_executable_bits_and_links(tmp_path, tools):
    plan = _installed(tmp_path)
    frozen = depcache.freeze(plan, tmp_path / ".depcache" / "frozen")
    archive = tmp_path / ".depcache" / "archive.tar.gz"
    packed = depcache.pack(frozen, archive)
    assert packed == {"sha256": hashlib.sha256(archive.read_bytes()).hexdigest(), "bytes": archive.stat().st_size}
    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert {name.split("/")[0] for name in names} == {"node_modules", "uv-cache"}
    assert "node_modules/left-pad/.cache/kept.txt" in names and not [name for name in names if name.startswith("node_modules/.cache")]

    # Into a checkout that has a `node_modules` from somewhere else, and an installer cache already in use.
    target = _elsewhere(tmp_path)
    _write(target.paths["node_modules"], {"stale/index.js": "old\n", "left-pad/index.js": "old\n"})
    _write(target.paths["uv-cache"], {"wheels-v5/pypi/boto3/boto3-1.0.whl": "the installer's own\n", "sdists-v9/kept": "kept\n"})
    depcache.unpack(archive, target, packed["sha256"])

    modules = target.paths["node_modules"]
    assert _tree(modules) == {name: value for name, value in _tree(plan.paths["node_modules"]).items() if not name.startswith(".cache")}
    assert os.access(modules / "vite" / "bin" / "vite.js", os.X_OK) and not os.access(modules / "left-pad" / "index.js", os.X_OK)
    assert (modules / "vite" / "bin" / "vite.js").stat().st_mode & 0o777 == 0o755
    assert os.readlink(modules / ".bin" / "vite") == "../vite/bin/vite.js" and (modules / ".bin" / "vite").read_text() == "#!/usr/bin/env node\n"
    assert (modules / "ms" / "index.js").read_text() == "module.exports = ms\n"
    assert (modules / "left-pad" / "LICENSE").stat().st_ino == (modules / "vite" / "LICENSE").stat().st_ino     # still one file
    assert (modules / "left-pad" / "index.js").stat().st_ino != (plan.paths["node_modules"] / "left-pad" / "index.js").stat().st_ino
    # The installer's cache is added to; what it already had is neither removed nor overwritten.
    assert _tree(target.paths["uv-cache"]) == {"sdists-v9": None, "sdists-v9/kept": "kept\n", "wheels-v5": None, "wheels-v5/pypi": None,
                                               "wheels-v5/pypi/boto3": None, "wheels-v5/pypi/boto3/boto3-1.0.whl": "the installer's own\n"}
    assert not target.paths["pip-cache"].exists()

    depcache.discard(frozen, archive)
    assert not frozen.exists() and not archive.exists()


def test_what_changes_in_the_working_copy_after_the_freeze_is_not_packed(tmp_path, tools):
    plan = _installed(tmp_path)
    modules = plan.paths["node_modules"]
    at_freeze = {name: value for name, value in _tree(modules).items() if not name.startswith(".cache")}
    frozen = depcache.freeze(plan, tmp_path / ".depcache" / "frozen")

    # The agent goes on working: a package more, a file fewer, and a file replaced the way installers do it.
    _write(modules, {"lodash/index.js": "module.exports = _\n", ".cache/vite/deps/chunk.js": "built\n"})
    (modules / "left-pad" / "package.json").unlink()
    (modules / "left-pad" / "index.js.tmp").write_text("module.exports = padded\n")
    os.replace(modules / "left-pad" / "index.js.tmp", modules / "left-pad" / "index.js")
    shutil.rmtree(modules / ".pnpm")
    assert _tree(modules) != at_freeze

    archive = tmp_path / ".depcache" / "archive.tar.gz"
    packed = depcache.pack(frozen, archive)
    target = _elsewhere(tmp_path)
    depcache.unpack(archive, target, packed["sha256"])
    assert _tree(target.paths["node_modules"]) == at_freeze
    assert (target.paths["node_modules"] / "left-pad" / "index.js").read_text() == "module.exports = pad\n"


def test_packing_runs_at_low_priority_with_fast_compression(tmp_path, tools, monkeypatch):
    frozen = depcache.freeze(_installed(tmp_path), tmp_path / ".depcache" / "frozen")
    started, popen = [], subprocess.Popen

    def recorded(command, *args, **kwargs):
        started.append(command)
        return popen(command, *args, **kwargs)
    monkeypatch.setattr(subprocess, "Popen", recorded)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert depcache.pack(frozen, tmp_path / "plain.tar.gz")
    assert started == [["nice", "-n", "19", "tar", "-C", str(frozen), "-cf", "-", "--", "node_modules", "uv-cache"],
                       ["nice", "-n", "19", "gzip", "-1"]]

    if WHICH("ionice"):                # disk priority too, where there is such a thing
        del started[:]
        monkeypatch.setattr(shutil, "which", WHICH)
        assert depcache.pack(frozen, tmp_path / "idle.tar.gz")
        assert [command[:5] for command in started] == [["nice", "-n", "19", "ionice", "-c3"]] * 2
        assert [command[-1] for command in started] == ["uv-cache", "-1"] and "tar" in started[0] and "gzip" in started[1]


def test_an_archive_over_the_cap_is_not_kept(tmp_path, tools):
    assert depcache.MAX_ARCHIVE_BYTES == 1024 ** 3
    modules = tmp_path / "repo" / "node_modules"
    modules.mkdir(parents=True)
    for number in range(8):
        (modules / f"blob-{number}").write_bytes(os.urandom(300_000))          # nothing gzip can make smaller
    frozen = depcache.freeze(depcache.Plan("key", {"node_modules": modules}, []), tmp_path / ".depcache" / "frozen")
    archive = tmp_path / ".depcache" / "archive.tar.gz"
    assert depcache.pack(frozen, archive, max_bytes=1_000_000) is None and not archive.exists()
    assert depcache.pack(frozen, archive, max_bytes=1000) is None and not archive.exists()
    packed = depcache.pack(frozen, archive, max_bytes=3_000_000)
    assert packed and 2_400_000 < packed["bytes"] == archive.stat().st_size <= 3_000_000
    assert depcache.pack(frozen, archive, max_bytes=packed["bytes"])["bytes"] == packed["bytes"]       # the cap itself is allowed
    assert depcache.pack(frozen, archive, max_bytes=packed["bytes"] - 1) is None and not archive.exists()


def test_a_failed_tar_or_an_empty_copy_leaves_no_archive(tmp_path, tools, monkeypatch):
    archive = tmp_path / "archive.tar.gz"
    (tmp_path / "empty").mkdir()
    assert depcache.pack(tmp_path / "empty", archive) is None and not archive.exists()
    assert depcache.pack(tmp_path / "missing", archive) is None and not archive.exists()

    frozen = depcache.freeze(_installed(tmp_path), tmp_path / ".depcache" / "frozen")
    fake = tmp_path / "bin" / "tar"
    _write(tmp_path, {"bin/tar": "#!/bin/sh\necho half an archive\nexit 2\n"})
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    assert depcache.pack(frozen, archive) is None and not archive.exists()


def test_an_archive_with_the_wrong_checksum_is_not_opened(tmp_path, tools):
    plan = _installed(tmp_path)
    archive = tmp_path / "archive.tar.gz"
    packed = depcache.pack(depcache.freeze(plan, tmp_path / ".depcache" / "frozen"), archive)
    target = _elsewhere(tmp_path)
    with pytest.raises(depcache.CacheError, match="SHA-256"):
        depcache.unpack(archive, target, "0" * 64)
    assert not (tmp_path / "restored").exists()
    with pytest.raises(depcache.CacheError):
        depcache.unpack(tmp_path / "missing.tar.gz", target, packed["sha256"])
    assert not (tmp_path / "restored").exists()
    # A `node_modules` that is there is not touched either.
    _write(target.paths["node_modules"], {"mine/index.js": "mine\n"})
    archive.write_bytes(archive.read_bytes() + b"\0")
    with pytest.raises(depcache.CacheError):
        depcache.unpack(archive, target, packed["sha256"])
    archive.write_bytes(b"not an archive at all")
    with pytest.raises(depcache.CacheError, match="could not be unpacked"):
        depcache.unpack(archive, target, hashlib.sha256(b"not an archive at all").hexdigest())
    assert _tree(tmp_path / "restored") == {"node_modules": None, "node_modules/mine": None, "node_modules/mine/index.js": "mine\n"}


@pytest.mark.parametrize("damage", [
    lambda data: data[:len(data) // 2],                                        # the download stopped half way
    lambda data: data[:len(data) // 2] + bytes(1000) + data[len(data) // 2 + 1000:],
])
def test_a_damaged_archive_leaves_no_partial_node_modules(tmp_path, tools, damage):
    modules = tmp_path / "repo" / "node_modules"
    modules.mkdir(parents=True)
    for number in range(8):
        (modules / f"blob-{number}").write_bytes(os.urandom(300_000))
    archive = tmp_path / "archive.tar.gz"
    assert depcache.pack(depcache.freeze(depcache.Plan("key", {"node_modules": modules}, []), tmp_path / ".depcache"), archive)
    archive.write_bytes(damage(archive.read_bytes()))

    target = _elsewhere(tmp_path)
    _write(target.paths["node_modules"], {"stale/index.js": "old\n"})
    with pytest.raises(depcache.CacheError):
        depcache.unpack(archive, target, hashlib.sha256(archive.read_bytes()).hexdigest())
    assert _tree(tmp_path / "restored") == {}                  # nothing half restored, and the stale one isn't back either


@pytest.mark.parametrize("members", [
    [("node_modules/../../escaped/evil.js", tarfile.REGTYPE, "evil\n")],
    [("node_modules/pkg/../../../escaped/evil.js", tarfile.REGTYPE, "evil\n")],
    [("../escaped", tarfile.DIRTYPE, None)],
    [("{outside}/evil.js", tarfile.REGTYPE, "evil\n")],                         # an absolute path
    [("escaped/evil.js", tarfile.REGTYPE, "evil\n")],                           # a top-level name the plan doesn't have
    [("node_modules/way-out", tarfile.SYMTYPE, "{outside}"), ("node_modules/way-out/evil.js", tarfile.REGTYPE, "evil\n")],
    [("node_modules/way-out", tarfile.SYMTYPE, "../../escaped"), ("node_modules/way-out/sub/evil.js", tarfile.REGTYPE, "evil\n")],
    [("node_modules/way-out", tarfile.SYMTYPE, "{outside}/victim"), ("node_modules/way-out", tarfile.REGTYPE, "evil\n")],
    [("node_modules/way-in", tarfile.LNKTYPE, "{outside}/victim"), ("node_modules/way-in", tarfile.REGTYPE, "evil\n")],
    [("node_modules/way-in", tarfile.LNKTYPE, "node_modules/../../escaped/victim")],
    [("node_modules/way-out", tarfile.SYMTYPE, "{outside}"), ("node_modules/way-in", tarfile.LNKTYPE, "node_modules/way-out/victim")],
    [("node_modules", tarfile.SYMTYPE, "{outside}"), ("node_modules/evil.js", tarfile.REGTYPE, "evil\n")],
])
def test_a_member_that_would_land_outside_its_directory_is_refused(tmp_path, members):
    outside = tmp_path / "restored" / "escaped"
    _write(outside, {"victim": "untouched\n"})
    members = [("node_modules", tarfile.DIRTYPE, None), ("node_modules/fine.js", tarfile.REGTYPE, "fine\n")] + members
    checksum = _archive(tmp_path / "archive.tar.gz", [(name.format(outside=outside), kind, value and value.format(outside=outside))
                                                      for name, kind, value in members])
    target = _elsewhere(tmp_path)
    with pytest.raises(depcache.CacheError):
        depcache.unpack(tmp_path / "archive.tar.gz", target, checksum)
    assert _tree(tmp_path / "restored") == {"escaped": None, "escaped/victim": "untouched\n"}
    assert (outside / "victim").stat().st_nlink == 1


# --- the download of a signed link -----------------------------------------------------------------

SIGNATURE = "c0ffee-signed-by-the-dispatcher"
BODY = bytes(range(256)) * 20              # 5120 bytes: several chunks, once a chunk is a kilobyte


class _Link(http.server.BaseHTTPRequestHandler):
    """Serves the server's `body` at any path: the first `head` bytes at once, the rest when `release` is set."""

    def do_GET(self):
        site = self.server
        if site.status != 200:
            self.send_error(site.status)
            return
        try:
            self.send_response(200)
            if site.announce:
                self.send_header("Content-Length", str(site.announce))
            self.end_headers()
            self.wfile.write(site.body[:site.head])
            self.wfile.flush()
            site.begun.set()
            site.release.wait(30)
            self.wfile.write(site.body[site.head:])
            self.wfile.flush()
        except OSError:                    # the download went away, as a discarded one does
            pass
        site.served.set()

    def log_message(self, *args):
        pass


@pytest.fixture
def link(monkeypatch):
    """A server on this machine standing in for S3. `link.url` is a signed link to `link.body`."""
    monkeypatch.setattr(depcache, "_CHUNK", 1024)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Link)
    server.daemon_threads = True
    server.body, server.status, server.announce, server.head = BODY, 200, len(BODY), 2048
    server.begun, server.release, server.served = threading.Event(), threading.Event(), threading.Event()
    server.release.set()                   # nothing is held back, unless a test clears it
    server.url = f"http://127.0.0.1:{server.server_address[1]}/deps/demo/current.tar.gz?X-Amz-Signature={SIGNATURE}"
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    yield server
    server.release.set()
    server.shutdown()
    server.server_close()


def _ended(download) -> None:
    """Wait for the download's thread to be gone."""
    download._thread.join(10)
    assert not download._thread.is_alive()


def test_a_download_gives_the_file_and_the_checksum_it_worked_out_on_the_way(tmp_path, link, monkeypatch, capsys):
    into = tmp_path / ".depcache" / "current.tar.gz"           # beside the checkout, and not there yet
    download = depcache.Download(link.url, into, max_bytes=len(BODY))
    assert download.seconds == 0
    download.start()
    download.start()                                           # once is enough
    monkeypatch.setattr(depcache.hashlib, "file_digest", None)                 # the file is not read again for it
    assert download.wait(10) == (into, hashlib.sha256(BODY).hexdigest())
    assert into.read_bytes() == BODY
    took = download.seconds
    assert 0 < took < 10 and download.seconds == took          # how long it took, and that is settled
    assert download.wait(10) == (into, hashlib.sha256(BODY).hexdigest())      # asking again is the same answer
    assert SIGNATURE not in "".join(capsys.readouterr())


def test_start_returns_while_the_body_is_still_on_its_way(tmp_path, link):
    link.release.clear()
    download = depcache.Download(link.url, tmp_path / "current.tar.gz")
    download.start()
    assert link.begun.wait(10) and not link.served.is_set()    # the server has sent a part and is holding the rest
    assert download.seconds > 0
    link.release.set()
    assert download.wait(10) == (tmp_path / "current.tar.gz", hashlib.sha256(BODY).hexdigest())
    assert (tmp_path / "current.tar.gz").read_bytes() == BODY


@pytest.mark.parametrize("status", [403, 404])
def test_an_expired_link_or_a_missing_object_is_a_cache_error(tmp_path, link, status, capsys):
    link.status = status
    download = depcache.Download(link.url, tmp_path / "current.tar.gz")
    download.start()
    with pytest.raises(depcache.CacheError, match=f"HTTP {status}") as raised:
        download.wait(10)
    assert raised.value.__cause__ is None and raised.value.__context__ is None     # urllib's error carries the link
    assert SIGNATURE not in str(raised.value) + "".join(capsys.readouterr())
    assert not (tmp_path / "current.tar.gz").exists()


@pytest.mark.parametrize("announced", [True, False])
def test_a_body_over_the_cap_is_a_cache_error_and_leaves_no_file(tmp_path, link, announced):
    link.announce = len(BODY) if announced else 0              # stopped when it says so, or else on the way
    download = depcache.Download(link.url, tmp_path / "current.tar.gz", max_bytes=len(BODY) - 1)
    download.start()
    with pytest.raises(depcache.CacheError, match="allowed"):
        download.wait(10)
    _ended(download)
    assert not (tmp_path / "current.tar.gz").exists()


def test_a_body_cut_short_is_a_cache_error_and_leaves_no_file(tmp_path, link):
    link.announce = len(BODY) + 100
    download = depcache.Download(link.url, tmp_path / "current.tar.gz")
    download.start()
    with pytest.raises(depcache.CacheError, match=f"{len(BODY)} of {len(BODY) + 100} bytes"):
        download.wait(10)
    assert not (tmp_path / "current.tar.gz").exists()


@pytest.mark.parametrize("url", ["http://127.0.0.1:{port}/current.tar.gz?X-Amz-Signature=" + SIGNATURE,       # nobody listens there
                                 "deps/demo/current.tar.gz?X-Amz-Signature=" + SIGNATURE,                     # urllib quotes this one back
                                 "http://127.0.0.1:{port}/cur rent.tar.gz?X-Amz-Signature=" + SIGNATURE])     # and http.client this one
def test_a_link_that_cannot_be_fetched_is_a_cache_error_that_does_not_quote_it(tmp_path, url, capsys):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))                           # bound and not listening: connecting to it is refused
        download = depcache.Download(url.format(port=taken.getsockname()[1]), tmp_path / "current.tar.gz")
        download.start()
        with pytest.raises(depcache.CacheError) as raised:
            download.wait(10)
    assert SIGNATURE not in str(raised.value) + "".join(capsys.readouterr())
    assert not (tmp_path / "current.tar.gz").exists()


def test_discarding_a_download_in_flight_does_not_wait_for_it_and_leaves_no_file(tmp_path, link):
    link.release.clear()
    into = tmp_path / "current.tar.gz"
    download = depcache.Download(link.url, into)
    download.start()
    assert link.begun.wait(10)
    until = time.monotonic() + 10
    while not into.exists() and time.monotonic() < until:
        time.sleep(0.01)
    assert into.exists()                                       # it is being written, and the rest is not coming yet

    before = time.monotonic()
    download.discard()
    download.discard()
    assert time.monotonic() - before < 5 and not link.served.is_set()
    assert not into.exists()
    with pytest.raises(depcache.CacheError, match="discarded"):
        download.wait(10)                                      # and nothing to wait for either
    took = download.seconds

    link.release.set()                                         # the rest arrives after all: the thread stops, and writes nothing
    _ended(download)
    assert not into.exists() and download.seconds == took
    with pytest.raises(depcache.CacheError, match="discarded"):
        download.wait(10)


def test_a_download_discarded_before_the_server_answers_never_makes_the_file(tmp_path, monkeypatch):
    answer = threading.Event()

    class Response(io.BytesIO):
        headers = {}

    def urlopen(url, timeout):
        answer.wait(10)
        return Response(BODY)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    download = depcache.Download("https://bucket.example/current.tar.gz", tmp_path / "current.tar.gz")
    download.start()
    download.discard()
    answer.set()
    _ended(download)
    assert not (tmp_path / "current.tar.gz").exists()


def test_a_download_can_be_discarded_before_it_starts_and_after_it_ends(tmp_path, link):
    never = depcache.Download(link.url, tmp_path / "never.tar.gz")
    with pytest.raises(depcache.CacheError, match="never started"):
        never.wait(1)
    never.discard()
    never.start()                                              # too late: nothing is fetched
    with pytest.raises(depcache.CacheError, match="discarded"):
        never.wait(1)
    assert not link.begun.is_set() and not (tmp_path / "never.tar.gz").exists() and never.seconds == 0

    whole = depcache.Download(link.url, tmp_path / "whole.tar.gz")
    whole.start()
    assert whole.wait(10)[0].read_bytes() == BODY
    whole.discard()
    whole.discard()
    assert not (tmp_path / "whole.tar.gz").exists()
    with pytest.raises(depcache.CacheError, match="discarded"):
        whole.wait(1)


def test_a_stalled_download_is_a_cache_error_when_the_wait_runs_out_and_is_given_up(tmp_path, link, capsys):
    link.release.clear()
    into = tmp_path / "current.tar.gz"
    download = depcache.Download(link.url, into)
    download.start()
    assert link.begun.wait(10)
    before = time.monotonic()
    with pytest.raises(depcache.CacheError, match="not finished after 0.2 seconds"):
        download.wait(0.2)
    assert 0.2 <= time.monotonic() - before < 5
    assert not into.exists()
    with pytest.raises(depcache.CacheError, match="not finished after 0.2 seconds"):
        download.wait(10)                                      # it is over: this doesn't wait ten seconds more
    assert time.monotonic() - before < 5

    link.release.set()
    _ended(download)
    assert not into.exists()
    with pytest.raises(depcache.CacheError, match="not finished after 0.2 seconds"):
        download.wait(10)
    assert SIGNATURE not in "".join(capsys.readouterr())


def test_a_connection_that_goes_silent_ends_the_thread_by_itself(tmp_path, link, monkeypatch):
    monkeypatch.setattr(depcache, "_SILENCE_SECONDS", 0.3)
    link.release.clear()
    download = depcache.Download(link.url, tmp_path / "current.tar.gz")
    download.start()
    with pytest.raises(depcache.CacheError, match="timed out"):
        download.wait(10)
    _ended(download)
    assert not (tmp_path / "current.tar.gz").exists() and 0.3 <= download.seconds < 10
