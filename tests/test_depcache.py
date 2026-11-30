"""The dependency cache's plan: which setups are covered, what is cached, and the key."""

import json
from pathlib import Path

import pytest

from agent import checks, depcache

NPM = {"package.json": json.dumps({"name": "app", "scripts": {"test": "vitest run"}}), "package-lock.json": '{"lockfileVersion": 3}'}
PNPM = {"package.json": json.dumps({"name": "app"}), "pnpm-lock.yaml": "lockfileVersion: '9.0'\n"}
PYTHON = {"requirements.txt": "boto3\n", "pyproject.toml": "[build-system]\n[project.optional-dependencies]\ndev = ['pytest']\n",
          "tests/test_a.py": ""}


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
