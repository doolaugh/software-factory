"""The dependency cache: which installs can be reused between runs, and under which key.

Every run installs the project's dependencies into a fresh sandbox before anything else happens
(the setup commands from `checks.load`). What that produces depends only on the manifests, the
commands and the sandbox they run in, so it can be kept in S3 under a key made from exactly those
and unpacked by a later run with the same key. `plan` is the part without side effects: it decides
whether a checkout's setup is covered, which directories hold the result, and the key. `freeze`,
`pack` and `unpack` are what happens on the sandbox's own disk. `save` puts them together for the
run that just installed: freeze, then pack, upload and record on the project, in the background.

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
    freeze   the cache is saved while the agent is already working, so what is saved is a copy
             made in an instant: hard links, beside the workspace. Packages installed, files
             deleted and files replaced (written new, then renamed) afterwards are not in it. A
             file rewritten in place is: both names are the same file. `node_modules/.cache` is
             left out, build tools write there.
    pack     tar and gzip at level 1, at the lowest CPU and disk priority, so the run doesn't
             feel it. An archive over `MAX_ARCHIVE_BYTES` is dropped.
    save     the archive goes to `deps/<project>/<key>/<sha256>.tgz` in the artifacts bucket, and
             only once that upload has returned is it recorded as the project's `deps_cache`
             (`key`, `sha256`, `bytes`, `at`), which is what the dispatcher signs a link to. The
             sandbox can write under `deps/` and read nothing there, so the upload is the only S3
             call made. The checksum is in the object's name: of two runs saving the same key
             at once, each records the object it wrote itself, never the other's bytes. A
             process that ends half-way has recorded nothing, and the next run saves again.
    unpack   only an archive whose SHA-256 is the expected one is opened. No member is written
             outside its directory. If anything goes wrong, a half-restored `node_modules` is
             removed and `CacheError` says so: the caller installs as usual.

Best effort throughout. Without an image id (an older deployment), or for a setup that isn't
covered, `plan` returns None and the installs just run, as they did before there was a cache.
"""

import gzip
import hashlib
import json
import os
import re
import shutil
import stat
import tarfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

VERSION = 1               # of what an archive holds and how the key is made: change it and every old entry is never found again
MAX_ARCHIVE_BYTES = 1 << 30    # 1 GiB. A larger archive is not kept: nothing is cached for that key.

# Left out of the frozen copy, by top-level name: what build tools write there are not dependencies.
_EXCLUDED = {"node_modules": frozenset({".cache"})}
# Restored whole: one that is there is removed first, and a failed restore leaves none. The others
# (the installers' caches) are merged into, and what they already hold stays.
_REPLACED = frozenset({"node_modules"})
_CHUNK = 1 << 20


class CacheError(Exception):
    """An archive could not be unpacked. Nothing of `node_modules` is left behind: install as usual."""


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


def discard(*paths: Path) -> None:
    """Remove a frozen copy or an archive. One that isn't there is fine."""
    for path in paths:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                path.unlink()
            except OSError:
                pass


def freeze(plan: Plan, into: Path) -> Path | None:
    """A hard-link copy of the plan's directories, each at `into/<name>`: `into`, or None.

    It takes no space and almost no time, and later changes to the directories don't reach it,
    except a file rewritten in place. Links stay links, they are not followed. `into` is replaced
    if it exists; it has to be on the directories' filesystem and outside all of them. None when
    there is nothing to copy or hard links can't be made, and then nothing is left at `into`:
    there is no falling back to a real copy."""
    sources = {name: path for name, path in plan.paths.items() if path.is_dir()}
    if any(into.resolve().is_relative_to(path.resolve()) for path in sources.values()):
        return None                # it would be copying itself, and clearing `into` would be clearing what it copies
    discard(into)
    try:
        for name, source in sources.items():
            into.mkdir(parents=True, exist_ok=True)
            _link_tree(source, into / name, _EXCLUDED.get(name, frozenset()))
    except OSError:                # another filesystem, a file that went away meanwhile: no copy, not half of one
        sources = {}
    if not sources:
        discard(into)
        return None
    return into


def _link_tree(source: Path, target: Path, excluded: frozenset) -> None:
    """Recreate the directories and links of `source` at `target`, and hard-link every other file."""
    pending = [(str(source), str(target), excluded)]
    while pending:
        here, there, skipped = pending.pop()
        os.mkdir(there)
        # The owner can always write: the copy has to be removable, and so does what is unpacked from it.
        os.chmod(there, stat.S_IMODE(os.stat(here).st_mode) | 0o700)
        with os.scandir(here) as entries:
            for entry in entries:
                if entry.name in skipped:
                    continue
                to = os.path.join(there, entry.name)
                if entry.is_symlink():
                    os.symlink(os.readlink(entry.path), to)
                elif entry.is_dir(follow_symlinks=False):
                    pending.append((entry.path, to, frozenset()))
                else:
                    os.link(entry.path, to, follow_symlinks=False)


def pack(frozen: Path, archive: Path, max_bytes: int = MAX_ARCHIVE_BYTES) -> dict | None:
    """Pack the frozen copy into `archive` (tar, gzip): `{"sha256": hex, "bytes": n}`, or None.

    Fast rather than small (gzip level 1), and at the lowest priority: the agent is working on the
    same machine. None, and no file, when the archive would be larger than `max_bytes` (packing
    stops there) or tar fails."""
    import subprocess              # here, not at the top: importing this module starts nothing and pulls in little

    low = ["nice", "-n", "19"]
    if shutil.which("ionice"):
        low += ["ionice", "-c3", "-t"]         # idle disk priority too; -t: run anyway where that can't be set
    digest, size, done = hashlib.sha256(), 0, False
    tar = squeeze = None
    try:
        names = sorted(os.listdir(frozen))
        if names:
            tar = subprocess.Popen([*low, "tar", "-C", str(frozen), "-cf", "-", "--", *names],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            squeeze = subprocess.Popen([*low, "gzip", "-1"], stdin=tar.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            tar.stdout.close()                 # gzip holds the pipe now: tar is told when gzip goes away
            with open(archive, "wb") as out:
                while size <= max_bytes and (chunk := squeeze.stdout.read(_CHUNK)):
                    out.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
            done = size <= max_bytes and squeeze.wait() == 0 and tar.wait() == 0
    except OSError:
        pass
    finally:
        for process in (squeeze, tar):
            if process:
                if process.poll() is None:
                    process.kill()
                process.wait()
        if squeeze:
            squeeze.stdout.close()
    if not done:
        discard(archive)
        return None
    return {"sha256": digest.hexdigest(), "bytes": size}


def save(project_id: str, plan: Plan, workdir: Path) -> threading.Thread | None:
    """Keep what the plan's directories hold now as the project's dependency cache: the thread doing it, or None.

    The caller waits only for the frozen copy at `workdir` (hard links: `freeze`, and its rules for
    where `workdir` may be). Everything slow happens in the daemon thread this starts and returns:
    pack the copy into `<workdir>.tgz`, upload that as `deps/<project_id>/<key>/<sha256>.tgz`, and
    only when the upload has returned write the project's `deps_cache`. The copy and the archive
    are deleted whatever happened. Nothing is cached when the archive is over `MAX_ARCHIVE_BYTES`.
    A failure in the thread is printed and goes no further. None when there was nothing to freeze."""
    frozen = freeze(plan, workdir)
    if frozen is None:
        print("[factory] dependency cache not saved: no frozen copy of the installed dependencies could be made")
        return None
    thread = threading.Thread(target=_save, args=(project_id, plan.key, frozen, workdir.with_name(workdir.name + ".tgz")),
                              name="depcache-save", daemon=True)
    try:
        thread.start()
    except BaseException:
        discard(frozen)
        raise
    return thread


def _save(project_id: str, key: str, frozen: Path, archive: Path) -> None:
    """The background part of `save`: pack, upload, record, clean up. Never raises."""
    try:
        packed = pack(frozen, archive, MAX_ARCHIVE_BYTES)
        if packed is None:
            print(f"[factory] dependency cache not saved: the archive could not be packed, or is larger than {MAX_ARCHIVE_BYTES} bytes")
            return
        import boto3               # here, as in `pack`: only a save needs them

        from factory import config, store

        # In parts when it is large, and nothing but writes: this role may not read or list `deps/`.
        boto3.client("s3", region_name=config.REGION).upload_file(
            str(archive), config.BUCKET_NAME, f"deps/{project_id}/{key}/{packed['sha256']}.tgz")
        # Only now, with the whole object in place, is it the project's current cache.
        store.update_project(project_id, deps_cache={
            "key": key, "sha256": packed["sha256"], "bytes": packed["bytes"],
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        print(f"[factory] dependency cache saved: {packed['bytes']} bytes under key {key}")
    except Exception as exc:  # noqa: BLE001 - the run goes on without a cache, and the next one tries again
        print(f"[factory] dependency cache not saved: {exc or type(exc).__name__}")
    finally:
        discard(frozen, archive)


def unpack(archive: Path, plan: Plan, sha256: str) -> None:
    """Unpack `archive` into the plan's directories, if its SHA-256 is `sha256`.

    `node_modules` is replaced; the installers' caches are merged into, and a file they already
    have stays. Every member lands inside the directory of its top-level name: an absolute path,
    a `..`, an unknown top-level name or a path through a link is refused. Links in the archive
    are recreated as they are and never followed, and nothing is written over what is already
    there: a path the archive names twice fails. Files belong to whoever unpacks.

    Raises CacheError for the wrong checksum (nothing is touched then) and for anything that goes
    wrong after it, with no `node_modules` left half restored."""
    try:
        with open(archive, "rb") as file:
            found = hashlib.file_digest(file, "sha256").hexdigest()
    except OSError as error:
        raise CacheError(f"{archive} can't be read: {error}") from error
    if found != sha256:
        raise CacheError(f"{archive} is not the archive that was stored: its SHA-256 is {found}, expected {sha256}")

    roots: dict[str, str] = {}             # top-level name -> the directory being filled
    real: set[str] = set()                 # directories below them known to be directories, not links
    try:
        with gzip.open(archive) as stream, tarfile.open(fileobj=stream, mode="r:") as tar:
            while (member := tar.next()) is not None:
                tar.members.clear()        # tarfile keeps every member it has read; nothing here looks one up again
                _restore(tar, member, plan, roots, real)
            while stream.read(_CHUNK):     # to the end of the file: gzip checks its own checksum there, tar stops before it
                pass
    except Exception as error:             # whatever it is, the caller's answer is the same: install as usual
        discard(*(Path(root) for name, root in roots.items() if name in _REPLACED))
        if isinstance(error, CacheError):
            raise
        raise CacheError(f"{archive} could not be unpacked: {error or type(error).__name__}") from error


def _restore(tar: tarfile.TarFile, member: tarfile.TarInfo, plan: Plan, roots: dict[str, str], real: set[str]) -> None:
    """Write one archive member to disk."""
    name, below = _member_path(member.name, plan)
    if name not in roots:
        roots[name] = _root(name, plan.paths[name])
        real.add(roots[name])
    if not below:
        if not member.isdir():
            raise CacheError(f"refused archive member {member.name!r}: not a directory")
        return
    target = os.path.join(roots[name], *below)
    _directory(roots[name], below[:-1], real)
    if member.isdir():
        _directory(roots[name], below, real, member.mode)
    elif name not in _REPLACED and os.path.lexists(target):
        pass                               # merging: what the installer already has stays
    elif member.issym():
        os.symlink(member.linkname, target)
    elif member.islnk():
        of, linked = _member_path(member.linkname, plan)
        if of != name or not linked:
            raise CacheError(f"refused archive member {member.name!r}: a hard link to {member.linkname!r}")
        _directory(roots[name], linked[:-1], real)
        os.link(os.path.join(roots[name], *linked), target, follow_symlinks=False)
    elif member.isreg():
        try:
            with open(target, "xb") as out:
                shutil.copyfileobj(tar.extractfile(member), out, _CHUNK)
                if out.tell() != member.size:
                    raise CacheError(f"archive member {member.name!r} is cut short")
                os.chmod(out.fileno(), member.mode & 0o777)
                os.utime(out.fileno(), (member.mtime, member.mtime))
        except BaseException:
            discard(Path(target))          # half a file in an installer's cache is worse than none
            raise
    # Anything else (a device, a pipe) is not a dependency and is left out.


def _member_path(name: str, plan: Plan) -> tuple[str, list[str]]:
    """An archive member's top-level name and its path below that; CacheError for one that belongs nowhere."""
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if name.startswith("/") or ".." in parts or not parts or parts[0] not in plan.paths:
        raise CacheError(f"refused archive member {name!r}: it is not inside one of {', '.join(plan.paths)}")
    return parts[0], parts[1:]


def _root(name: str, path: Path) -> str:
    """The directory an archive's top-level name is unpacked into, made ready."""
    if name in _REPLACED:
        discard(path)
        path.mkdir(parents=True)
        return str(path)
    path.mkdir(parents=True, exist_ok=True)
    return os.path.realpath(path)


def _directory(root: str, below: list[str], real: set[str], mode: int | None = None) -> None:
    """Make sure `root/<below>` is a directory with only directories on the way, creating what is missing.

    A link in the way is refused: what the archive says is below it would be written wherever it points."""
    path = os.path.join(root, *below)
    if path in real:
        return
    path = root
    for at, part in enumerate(below, 1):
        path = os.path.join(path, part)
        if path in real:
            continue
        try:
            os.mkdir(path)
            if mode is not None and at == len(below):
                os.chmod(path, mode & 0o777 | 0o700)
        except FileExistsError:
            if not stat.S_ISDIR(os.lstat(path).st_mode):
                raise CacheError(f"refused to unpack into {path}: not a directory") from None
        real.add(path)
