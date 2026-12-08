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
EXCERPT = 140                  # characters of a message that search() shows around the word it found


class History(Protocol):
    """A store of archived conversations. `item_id` "" is the project's chat, anything else one work item's."""

    def list(self, project_id: str, item_id: str = "") -> list[dict]:
        """Summaries, newest first by `active_at`:
        {"id", "title", "created_at", "active_at", "messages": how many were said, "item_id"}."""
        ...

    def search(self, project_id: str, query: str, item_id: str = "", items: bool = False) -> list[dict]:
        """The summaries of `list`, each with an `excerpt`, of the conversations that have every word of
        `query` in their title or in what the person and the assistant said, whatever the case. With
        `items`, and no `item_id`, the conversations of the project's work items are searched as well."""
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


def _unfolded(text: str, at: int) -> int:
    """The index in `text` of the character that position `at` of `text.casefold()` came from. Folding
    can lengthen a character ("ß" becomes "ss"), so the two do not always line up."""
    reached = 0
    for index, char in enumerate(text):
        reached += len(char.casefold())
        if reached > at:
            return index
    return len(text)


def _excerpt(text: str, words: list[str] | tuple = ()) -> str:
    """About EXCERPT characters of a message on one line, with "…" where it was cut: around the first
    place one of `words` (casefolded) occurs in it, or its start when none does. It is cut between
    words where it can be."""
    text = " ".join(text.split())
    folded = text.casefold()
    start, end = min(((folded.find(w), folded.find(w) + len(w)) for w in words if w in folded), default=(0, 0))
    if len(folded) != len(text):
        start, end = _unfolded(text, start), (_unfolded(text, end - 1) + 1 if end else 0)
    low = max(start - max(EXCERPT - (end - start), 0) // 2, 0)
    high = min(low + EXCERPT, len(text))
    low = max(min(low, high - EXCERPT), 0)
    if low and text[low - 1] != " " and " " in text[low:start]:
        low = text.index(" ", low, start) + 1
    if high < len(text) and text[high] != " " and " " in text[end:high]:
        high = text.rindex(" ", end, high)
    return ("…" if low else "") + text[low:high].strip() + ("…" if high < len(text) else "")


def _found(record: dict, words: list[str]) -> str | None:
    """The excerpt to show for a conversation that has every one of `words` (casefolded) in its title
    or in what was said in it, or None when a word is in neither. What was said is the text of the
    SPOKEN events and nothing else of them: no tool's output, no note, no screenshot's name."""
    title, events = record.get("title"), record.get("events")
    title = title.casefold() if isinstance(title, str) else ""
    missing = [w for w in words if w not in title]
    first = hit = None
    for event in events if isinstance(events, list) else []:
        if not isinstance(event, dict) or event.get("type") not in SPOKEN:
            continue
        text = event.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        if first is None:
            first = text
        folded = text.casefold()
        if hit is None and any(w in folded for w in words):
            hit = text
        missing = [w for w in missing if w not in folded]
        if hit is not None and not missing:
            break
    if missing:
        return None
    return _excerpt(hit, words) if hit is not None else _excerpt(first or "")


def summary_of(conversation_id: str, record: dict, item_id: str, written: float) -> dict:
    """What a list shows of a conversation's record (History.list). `written` is when the record was
    written, for one that does not say when it was started or last active. It is the rule for an
    archived conversation and for a chat's current one (AssistantApi._assistant_current) alike."""
    title, events = record.get("title"), record.get("events")
    return {
        "id": conversation_id,
        "title": title.strip() if isinstance(title, str) and title.strip() else UNTITLED,
        "created_at": _number(record.get("created_at"), written),
        "active_at": _number(record.get("active_at"), written),
        "messages": sum(1 for e in events if isinstance(e, dict) and e.get("type") in SPOKEN) if isinstance(events, list) else 0,
        "item_id": item_id,
    }


def _words(query) -> list[str]:
    """The words a search looks for: those of `query`, casefolded, each once."""
    return list(dict.fromkeys(query.casefold().split())) if isinstance(query, str) else []


def excerpt_of(record: dict, query) -> str | None:
    """The `excerpt` History.search gives a conversation's record for `query`: "" for a query without a
    word, which finds everything, and None when the record does not have every word. For a record
    that is not in a store: a chat's current conversation."""
    words = _words(query)
    return _found(record, words) if words else ""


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
    def _record(path: Path) -> dict | None:
        """One file's record, or None when it is not a conversation that can be read."""
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return record if isinstance(record, dict) else None

    @classmethod
    def _summary(cls, path: Path, mtime: float, item_id: str, record: dict | None = None) -> dict | None:
        """One file's summary, or None when it is not a conversation that can be read. The record itself
        is let go of here, so a listing holds one conversation at a time. search() has read the file
        already and passes its `record`."""
        record = cls._record(path) if record is None else record
        return None if record is None else summary_of(path.stem, record, item_id, mtime)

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

    def search(self, project_id: str, query: str, item_id: str = "", items: bool = False) -> list[dict]:
        """A scan of the files: each is read, matched and let go of, and only the summary and the
        excerpt of a match are kept. There is no index to build or to keep in step with the files.
        The excerpt is of the first message that has one of the words, or the start of the first
        message when they are all in the title; an empty query finds everything, with no excerpt.
        `items` with an `item_id` is that item alone."""
        folder, item_id = self._folder(project_id, item_id)
        words = _words(query)
        chats = [(folder, item_id)]
        if items and not item_id:
            chats += [self._folder(project_id, item) for _, item in self.scopes(project_id) if item]
        found = []
        for folder, item_id in chats:
            if not words:
                found += [{**summary, "excerpt": ""} for summary in self.list(project_id, item_id)]
                continue
            found += filter(None, (self._match(path, item_id, words) for path in self._conversations(folder)))
        return sorted(found, key=lambda s: (s["active_at"], s["created_at"], s["id"]), reverse=True)

    def _match(self, path: Path, item_id: str, words: list[str]) -> dict | None:
        """One file's summary and excerpt when it has every word, else None. The record is let go of here."""
        try:
            mtime = path.stat().st_mtime
        except OSError:             # deleted since the folder was read
            return None
        record = self._record(path)
        excerpt = _found(record, words) if record is not None else None
        return None if excerpt is None else {**self._summary(path, mtime, item_id, record), "excerpt": excerpt}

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
