"""Past conversations of the Factory view's assistant, kept on this machine.

The chat (desktop/assistant_api.py) holds one conversation per project and one per work item. This is
where the ones that are over are kept, one file each, beside the chat's own files:

    <root>/<project>/history/project/<id>.json        archived conversations of the project's chat
    <root>/<project>/history/project/<id>.images/     its screenshots
    <root>/<project>/history/items/<item>/<id>.json   archived conversations of one work item's chat
    <root>/<project>/history/items/<item>/<id>.images/

`<root>` is the chat's state directory (~/.cloudagent/assistant/) and `<id>` is `uuid.uuid4().hex`. A
record is what the chat saves plus what a list of conversations needs:

    {"id", "title", "created_at", "active_at", "messages", "events", "usage"}

`History` is what the chat uses of a store; `LocalHistory`, on local files, is the only one. Nothing
here is sent anywhere, and nothing here takes a lock of the chat.
"""

# `list` is a method of the classes below, so inside them the name is no longer the built-in type:
# annotations such as `-> list[dict]` are kept as text instead of being evaluated there.
from __future__ import annotations

import json
import math
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Protocol

PROJECT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")              # as AssistantApi._assistant_chat checks them
ITEM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,59}")
CONVERSATION_ID = re.compile(r"[0-9a-f]{32}")
UNTITLED = "Untitled conversation"
SPOKEN = ("user", "text")      # the UI events that are a message: from the person, from the assistant


class History(Protocol):
    """A store of archived conversations. `item_id` "" is the project's chat, anything else one work item's."""

    def list(self, project_id: str, item_id: str = "") -> list[dict]:
        """Summaries, newest first by `active_at`:
        {"id", "title", "created_at", "active_at", "messages": how many were said, "item_id"}."""
        ...

    def load(self, project_id: str, item_id: str, conversation_id: str, images_to: Path | None = None) -> dict:
        """The whole record; KeyError if it is not there. With `images_to`, its screenshots are moved to that folder."""
        ...

    def save(self, project_id: str, item_id: str, record: dict, images: Path | None = None) -> None:
        """Write the record under `record["id"]`. With `images`, that folder becomes the conversation's screenshots."""
        ...

    def delete(self, project_id: str, item_id: str, conversation_id: str) -> bool:
        """Remove the conversation and its screenshots; False if it was not there."""
        ...

    def scopes(self, project_id: str | None = None) -> list[tuple[str, str]]:
        """The (project_id, item_id) pairs that have an archived conversation, of one project or of all."""
        ...


def _number(value, default: float) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return value
    return default


def _move(folder: Path, to: Path) -> None:
    """Move a folder of screenshots to `to`, in place of what is there."""
    if to.is_dir() and not to.is_symlink():
        shutil.rmtree(to)
    elif to.exists() or to.is_symlink():
        to.unlink()
    to.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(folder), str(to))


class LocalHistory:
    """`History` on local files under `root`, the chat's state directory."""

    def __init__(self, root: Path):
        self.root = Path(root)
        # What list() read last time: path -> (mtime, size, summary or None for a file that can't be read).
        self._summaries: dict[Path, tuple[int, int, dict | None]] = {}
        self._lock = threading.Lock()       # this store's own: the cache above, and two writers of one file

    # ---- paths -------------------------------------------------------------

    def _folder(self, project_id: str, item_id: str = "") -> tuple[Path, str]:
        """Where a chat's archived conversations are, and the item id as text. Every id is checked before
        it becomes part of a path, so no path leaves `root`."""
        item_id = str(item_id or "")
        if not isinstance(project_id, str) or not PROJECT_ID.fullmatch(project_id):
            raise ValueError("Unknown project.")
        if item_id and not ITEM_ID.fullmatch(item_id):
            raise ValueError("Unknown item.")
        history = self.root / project_id / "history"
        return (history / "items" / item_id if item_id else history / "project"), item_id

    def _path(self, project_id: str, item_id: str, conversation_id: str) -> Path:
        folder, _ = self._folder(project_id, item_id)
        if not isinstance(conversation_id, str) or not CONVERSATION_ID.fullmatch(conversation_id):
            raise ValueError("Unknown conversation.")
        return folder / f"{conversation_id}.json"

    @staticmethod
    def _conversations(folder: Path) -> list[Path]:
        """The conversation files of a folder. Anything else in it (a leftover .tmp, screenshots) is not one."""
        try:
            return sorted(p for p in folder.iterdir() if p.suffix == ".json" and CONVERSATION_ID.fullmatch(p.stem))
        except OSError:
            return []

    # ---- reading -----------------------------------------------------------

    @staticmethod
    def _summary(path: Path, mtime: float, item_id: str) -> dict | None:
        """One file's summary, or None when it is not a conversation that can be read. The record itself
        is let go of here, so a listing holds one conversation at a time."""
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict):
            return None
        title, events = record.get("title"), record.get("events")
        return {
            "id": path.stem,
            "title": title.strip() if isinstance(title, str) and title.strip() else UNTITLED,
            "created_at": _number(record.get("created_at"), mtime),
            "active_at": _number(record.get("active_at"), mtime),
            "messages": sum(1 for e in events if isinstance(e, dict) and e.get("type") in SPOKEN) if isinstance(events, list) else 0,
            "item_id": item_id,
        }

    def list(self, project_id: str, item_id: str = "") -> list[dict]:
        folder, item_id = self._folder(project_id, item_id)
        found, seen = [], set()
        for path in self._conversations(folder):
            try:
                stat = path.stat()
            except OSError:         # deleted since the folder was read
                continue
            seen.add(path)
            with self._lock:
                known = self._summaries.get(path)
            if known and known[:2] == (stat.st_mtime_ns, stat.st_size):
                summary = known[2]
            else:
                summary = self._summary(path, stat.st_mtime, item_id)
                with self._lock:
                    self._summaries[path] = (stat.st_mtime_ns, stat.st_size, summary)
            if summary:
                found.append(dict(summary))
        with self._lock:            # forget what is no longer in this folder
            for path in [p for p in self._summaries if p.parent == folder and p not in seen]:
                del self._summaries[path]
        return sorted(found, key=lambda s: (s["active_at"], s["created_at"], s["id"]), reverse=True)

    def load(self, project_id: str, item_id: str, conversation_id: str, images_to: Path | None = None) -> dict:
        """With `images_to`, the screenshots are moved there in place of whatever that folder held. A
        conversation without screenshots moves nothing and leaves `images_to` as it is."""
        path = self._path(project_id, item_id, conversation_id)
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            record = None
        if not isinstance(record, dict):        # missing, or not a conversation: list() doesn't show it either
            raise KeyError(conversation_id)
        images = path.with_suffix(".images")
        if images_to is not None and images.is_dir():
            _move(images, Path(images_to))
        return record

    def scopes(self, project_id: str | None = None) -> list[tuple[str, str]]:
        """A chat counts once it has a conversation file, readable or not: the files are not opened."""
        if project_id is None:
            try:
                projects = sorted(p.name for p in self.root.iterdir() if PROJECT_ID.fullmatch(p.name) and p.is_dir())
            except OSError:
                projects = []
        else:
            self._folder(project_id)
            projects = [project_id]
        found = []
        for project in projects:
            history = self.root / project / "history"
            if self._conversations(history / "project"):
                found.append((project, ""))
            try:
                items = sorted(p.name for p in (history / "items").iterdir() if ITEM_ID.fullmatch(p.name))
            except OSError:
                items = []
            found.extend((project, item) for item in items if self._conversations(history / "items" / item))
        return found

    # ---- writing -----------------------------------------------------------

    def save(self, project_id: str, item_id: str, record: dict, images: Path | None = None) -> None:
        """The record is written first, to a temporary file that then takes the conversation's place, so
        a reader finds the old record or the new one and never half of one. `images` that is not a
        folder (the conversation had no screenshots) is taken as none given."""
        if not isinstance(record, dict):
            raise ValueError("Unknown conversation.")
        path = self._path(project_id, item_id, record.get("id"))
        text = json.dumps(record)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with self._lock:
            try:
                tmp.write_text(text, encoding="utf-8")
                tmp.replace(path)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
            self._summaries.pop(path, None)
            if images is not None and Path(images).is_dir():
                _move(Path(images), path.with_suffix(".images"))

    def delete(self, project_id: str, item_id: str, conversation_id: str) -> bool:
        path = self._path(project_id, item_id, conversation_id)
        with self._lock:
            self._summaries.pop(path, None)
            try:
                path.unlink()
                there = True
            except FileNotFoundError:
                there = False
            path.with_suffix(".tmp").unlink(missing_ok=True)
            shutil.rmtree(path.with_suffix(".images"), ignore_errors=True)
        return there


def expire(history: History, days: int, now: float | None = None) -> int:
    """Remove the archived conversations not touched for `days` days, and return how many that was.
    A conversation is touched when a message is added to it (`active_at`); renaming it does not count.
    `days` of 0 or less removes nothing. Only archived conversations are looked at: the store does not
    hold a chat's current conversation, which therefore never expires here, however old it is."""
    if days <= 0:
        return 0
    before = (time.time() if now is None else now) - days * 86400
    removed = 0
    for project_id, item_id in history.scopes():
        for summary in history.list(project_id, item_id):
            if summary["active_at"] < before and history.delete(project_id, item_id, summary["id"]):
                removed += 1
    return removed
