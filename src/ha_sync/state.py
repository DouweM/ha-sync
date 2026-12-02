"""What ha-sync last pushed to or pulled from HA, per entity, per checkout.

The three-way diff needs a base: the state both sides last agreed on. Git
HEAD is that only if every push and pull is committed right away. Push v1,
edit, push v2 without committing, and HEAD (v0) makes v1 in HA look like an
edit made in HA's UI, so the second push is held back as a conflict. Commit
first and push after, and HA's older version looks like the HA-side change.

So ha-sync records, after each entity it pushes or pulls successfully, the
content both sides then had, and uses that as the entity's base, falling back
to HEAD for anything it hasn't touched yet. The record lives in the git dir
(`.git/ha-sync/`), per checkout and never committed, keyed by the directory
ha-sync runs in (a repo can hold more than one) and, inside the file, by the
HA instance.

Values are the entity as ha-sync's own syncer reads it (normalised by the
same function as the other sides when compared), or None for "absent on both
sides" after a deletion. Dashboards are recorded per view (see
DashboardSyncer.compute_view_three_way), as already-normalised units.

Each record also notes HEAD's version of the entity (a hash) and HEAD's
commit at the time. A file back at HEAD's version while HA still has the
recorded one is either an edit committed since (push it) or a checkout,
stash or reset after the push (pushing would revert HA): it is the first
only if HEAD's version changed in a commit that descends from the recorded
one (`committed_since`).

Two runs at once (two terminals, two agents) must not lose each other's
records: saving takes a lock, re-reads the file and applies only this run's
own changes to it, entity by entity, then replaces the file atomically.
"""

import contextlib
import fcntl
import json
import os
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import logfire
from rich.console import Console

from ha_sync.sync.base import BaseSyncer

VERSION = 2

console = Console(stderr=True)

_DELETE = object()


def _git(*args: str) -> str | None:
    try:
        result = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def syncer_key(syncer: BaseSyncer) -> str:
    """One namespace per syncer (config entry syncers per domain)."""
    return f"{type(syncer).__name__}/{syncer.entity_type}"


def dashboard_unit_key(dir_name: str, unit: str) -> str:
    return f"{dir_name}\x1f{unit}"


class SyncState:
    """The record, loaded once per command and saved after it acts."""

    def __init__(self, path: Path, url: str) -> None:
        self.path = path
        self.url = url
        # This run's own writes, applied onto whatever is on disk at save time.
        self._changes: dict[tuple[str, str], Any] = {}
        # HEAD's version of each entity this run compared (see note_heads).
        self._heads: dict[tuple[str, str], str] = {}
        self._commit = _git("rev-parse", "HEAD")
        self._ancestors: dict[str, bool] = {}
        with self._locked():
            data = self._read().get(url, {})
        self._data: dict[str, dict[str, Any]] = data if isinstance(data, dict) else {}

    @classmethod
    def for_checkout(cls, url: str) -> "SyncState | None":
        """The record for the git checkout ha-sync runs in; None outside git."""
        git_dir = _git("rev-parse", "--absolute-git-dir")
        if not git_dir:
            return None
        prefix = _git("rev-parse", "--show-prefix") or ""
        name = prefix.strip("/").replace("/", "__") or "root"
        return cls(Path(git_dir) / "ha-sync" / f"{name}.json", url)

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """An exclusive lock on the record's lock file, if it can be had."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(self.path.with_suffix(".lock"), "a")  # noqa: SIM115
        except OSError:
            yield  # Read-only git dir: no records will be saved either.
            return
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
        finally:
            handle.close()  # Releases the lock.

    def _read(self) -> dict[str, Any]:
        """Every instance's records on disk; empty (with a warning) if unreadable."""
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return {}
        except OSError as e:
            self._warn(f"can't read {self.path} ({e})")
            return {}
        try:
            raw = json.loads(text)
            if not isinstance(raw, dict) or raw.get("version") != VERSION:
                raise ValueError("not a version 2 record")
            instances = raw.get("instances")
            if not isinstance(instances, dict):
                raise ValueError("no instances")
            return instances
        except ValueError as e:
            self._warn(f"ignoring {self.path} ({e})")
            return {}

    def _warn(self, message: str) -> None:
        console.print(
            f"[yellow]ha-sync state: {message}; git HEAD is the base for what it held.[/yellow]"
        )
        logfire.warn("Sync state: {message}", message=message)

    def _entries(self, syncer: BaseSyncer) -> dict[str, Any]:
        entries = self._data.get(syncer_key(syncer), {})
        return entries if isinstance(entries, dict) else {}

    def recorded(self, syncer: BaseSyncer) -> dict[str, Any]:
        """entity key -> last synced content (None: absent on both sides)."""
        return {
            key: entry.get("value")
            for key, entry in self._entries(syncer).items()
            if isinstance(entry, dict)
        }

    def note_heads(self, syncer: BaseSyncer, heads: dict[str, str]) -> None:
        """HEAD's version (content_hash) of these entities, kept with what is
        recorded for them in this run."""
        namespace = syncer_key(syncer)
        for key, head in heads.items():
            self._heads[(namespace, key)] = head

    def committed_since(self, syncer: BaseSyncer, key: str, head: str) -> bool:
        """Whether HEAD's version (`head`, a content_hash) of this entity was
        committed after ha-sync recorded it: it differs from the one noted
        then, and HEAD descends from the commit of that time."""
        entry = self._entries(syncer).get(key)
        if not isinstance(entry, dict) or entry.get("head") in (None, head):
            return False
        commit = entry.get("commit")
        if not commit or not self._commit:
            return False
        if commit not in self._ancestors:
            self._ancestors[commit] = (
                _git("merge-base", "--is-ancestor", commit, self._commit) is not None
            )
        return self._ancestors[commit]

    def record(self, syncer: BaseSyncer, key: str, value: Any) -> None:
        # Round-trip through JSON now, so what is compared in this run is
        # what the next run will read back.
        value = json.loads(json.dumps(value, default=str)) if value is not None else None
        namespace = syncer_key(syncer)
        entry = {
            "value": value,
            "head": self._heads.get((namespace, key)),
            "commit": self._commit,
        }
        self._data.setdefault(namespace, {})[key] = entry
        self._changes[(namespace, key)] = entry

    def forget(self, syncer: BaseSyncer, key: str) -> None:
        """Back to HEAD as this entity's base."""
        self._entries(syncer).pop(key, None)
        self._changes[(syncer_key(syncer), key)] = _DELETE

    def forget_dashboard(self, syncer: BaseSyncer, dir_name: str) -> None:
        for key in [k for k in self._entries(syncer) if k.startswith(f"{dir_name}\x1f")]:
            self.forget(syncer, key)

    def save(self) -> None:
        if not self._changes:
            return
        try:
            with self._locked():
                instances = self._read()
                entities = instances.setdefault(self.url, {})
                for (namespace, key), value in self._changes.items():
                    if value is _DELETE:
                        entities.get(namespace, {}).pop(key, None)
                    else:
                        entities.setdefault(namespace, {})[key] = value
                fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".state-", suffix=".tmp")
                try:
                    with os.fdopen(fd, "w") as f:
                        json.dump(
                            {"version": VERSION, "instances": instances},
                            f,
                            indent=1,
                            sort_keys=True,
                            default=str,
                        )
                    os.replace(tmp, self.path)
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp)
                    raise
            self._changes.clear()
        except OSError as e:
            # Without the record the next run falls back to HEAD: safe, only
            # more cautious.
            self._warn(f"could not save {self.path} ({e})")
