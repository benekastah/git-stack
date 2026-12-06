"""The answers StackCore.remembered remembers, kept in a file of their own."""

import contextlib
import json
import os
import pathlib
import tempfile
import threading
from collections.abc import Collection
from typing import cast


class CheckCache:
    """{branch: {key: value}}, as JSON in path.

    Kept out of git config, since writing that takes .git/config's lock, and
    any other git config write that comes at that moment (e.g. a sync in
    another terminal, while an editor's status bar refreshes info) fails.

    Read once, and written once, when the command is done with it (flush):
    what a command learns is the result of its plan, written from those
    results, not while its checks run, so a check reads its answer as an
    input and gives the new one back. Each write replaces the file, so
    readers never see half of one. Processes writing at once can drop each
    other's answers, which only means checking again. Safe to use from
    several threads.
    """

    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, str]] | None = None
        # What this command changed, to write over what's in the file then:
        # {branch: {key: value, or None to forget it}}, and the branches it
        # forgot entirely.
        self._changes: dict[str, dict[str, str | None]] = {}
        self._forgotten: set[str] = set()

    def get(self, branch: str, key: str) -> str | None:
        with self._lock:
            return self._view().get(branch, {}).get(key)

    def set(self, branch: str, key: str, value: str) -> None:
        """Remember value for branch's key, to be written by flush."""
        with self._lock:
            self._view().setdefault(branch, {})[key] = value
            self._changes.setdefault(branch, {})[key] = value

    def forget(self, branch: str, keys: Collection[str] | None = None) -> None:
        """Forget keys (default: all) of branch, from the file when flushed."""
        with self._lock:
            entries = self._view()
            if keys is None:
                entries.pop(branch, None)
                self._changes.pop(branch, None)
                self._forgotten.add(branch)
                return
            for key in keys:
                entries.get(branch, {}).pop(key, None)
                self._changes.setdefault(branch, {})[key] = None

    def flush(self, tracked: Collection[str]) -> None:
        """Write what this command changed over what's in the file now (which other
        processes may have written since it was read), keeping only the branches in
        tracked, so the file doesn't grow with every branch ever checked."""
        with self._lock:
            if not self._changes and not self._forgotten:
                return
            entries = {b: keys for b, keys in self._read().items() if b not in self._forgotten}
            for branch, changes in self._changes.items():
                keys = entries.setdefault(branch, {})
                for key, value in changes.items():
                    if value is None:
                        keys.pop(key, None)
                    else:
                        keys[key] = value
            self._write({b: keys for b, keys in entries.items() if b in tracked and keys})
            self._changes, self._forgotten = {}, set()

    def _view(self) -> dict[str, dict[str, str]]:
        """The answers as this command sees them: the file as read once, with its
        changes. The caller holds the lock."""
        if self._entries is None:
            self._entries = self._read()
        return self._entries

    def _read(self) -> dict[str, dict[str, str]]:
        try:
            entries = json.loads(self.path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            return {}
        if not isinstance(entries, dict):
            return {}
        # JSON's objects have string keys; their values are checked here.
        return {
            b: {k: v for k, v in cast("dict[str, object]", keys).items() if isinstance(v, str)}
            for b, keys in cast("dict[str, object]", entries).items()
            if isinstance(keys, dict)
        }

    def _write(self, entries: dict[str, dict[str, str]]) -> None:
        """Replace the file with entries. Failing to only means checking again."""
        temp = None
        try:
            fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".git-stack-cache-")
            temp = pathlib.Path(name)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(entries, f)
            temp.replace(self.path)
        except OSError:
            # E.g. on Windows, while another process has the cache open.
            if temp is not None:
                with contextlib.suppress(OSError):
                    temp.unlink(missing_ok=True)
