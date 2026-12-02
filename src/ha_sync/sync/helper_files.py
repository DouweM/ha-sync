"""Where a config entry helper's file lives.

Config entry helpers (integration, utility_meter, switch_as_x, ... and the
template and group helpers) are keyed by their entry_id, but stored in files
named after something readable. Both syncer families name and move those
files through this module, so the naming rule lives in one place
(`helper_filename`) and no write ever lands on a file that belongs to another
helper (`place_helper_files`).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ha_sync.utils import dump_yaml, filename_from_name, slugify

# Helper types whose entity id says less than their display name: a switch_as_x
# entity is named after the device it wraps (`light.hall_lights_relay_switch_0`,
# `switch.mss620_8660_outlet2`), while its name is what the room calls it.
NAMED_BY_DISPLAY_NAME = frozenset({"switch_as_x"})


def helper_filename(data: Mapping[str, Any], entry_id: str, by_name: bool = False) -> str:
    """The file a helper wants to live in. THE naming rule; change it here.

    Named after the entity's object id (`sensor.douwe_where` ->
    `douwe_where.yaml`, a short `douwe_where` the same), like every other
    synced object is named after its id, so a helper whose display name is
    short or shared ("Douwe", or two "Grid Energy"s) still gets a file that
    says what it is, and changing the display name doesn't move the file.
    Only a helper with no entity id yet (created locally, never pushed) falls
    back to its name. With `by_name` (the types in NAMED_BY_DISPLAY_NAME) the
    display name always wins.
    """
    entity_id = data.get("id")
    if isinstance(entity_id, str) and not by_name:
        object_id = slugify(entity_id.split(".", 1)[-1])
        if object_id:
            return f"{object_id}.yaml"
    return filename_from_name(data.get("name") or "", entry_id)


def primary_entity(
    entity_entries: list[dict[str, Any]], entry_id: str, entity_domain: str | None
) -> dict[str, Any] | None:
    """The entity whose id stands for a helper that has several.

    A utility meter with tariffs has a sensor per tariff and a select; the
    registry's order is not something to name a file after. Prefer the entity
    HA keyed by the entry itself (unique_id == entry_id), then one in the
    helper's own domain, then the registry's first.
    """
    if not entity_entries:
        return None
    for entity in entity_entries:
        if entity.get("unique_id") == entry_id:
            return entity
    if entity_domain:
        for entity in entity_entries:
            if str(entity.get("entity_id", "")).split(".", 1)[0] == entity_domain:
                return entity
    return entity_entries[0]


@dataclass
class HelperFile:
    """One helper to place in a directory.

    `data` names the file (through `helper_filename`), `current` is the file
    it lives in now (None for a new one), and `content` is what to write
    (None keeps the file as it is: a plain rename).
    """

    key: str
    entry_id: str
    data: Mapping[str, Any]
    current: str | None = None
    content: dict[str, Any] | None = None


Action = Literal["created", "renamed", "updated", "unchanged"]


@dataclass
class Placement:
    key: str
    action: Action
    old: Path | None
    new: Path


class PlacementError(Exception):
    """place_helper_files stopped part way.

    `done` are the placements that happened (written or moved); `failed` are
    the ones that didn't, each back in the file it was in before (or named in
    the message, if it couldn't be put back). Callers report only `failed` as
    errors: the rest really are on disk.
    """

    def __init__(self, message: str, done: list[Placement], failed: list[Placement]) -> None:
        super().__init__(message)
        self.done = done
        self.failed = failed


def _yaml_files(directory: Path) -> set[str]:
    if not directory.is_dir():
        return set()
    return {p.name for p in directory.glob("*.yaml")}


def plan_helper_files(
    directory: Path, files: Iterable[HelperFile], by_name: bool = False
) -> dict[str, str]:
    """Decide the file each helper ends up in. Pure: touches nothing.

    Every `*.yaml` already in `directory` that isn't the current file of one of
    `files` stays where it is and is never written to: other helpers' files,
    orphans, new files without an entry_id yet. A helper already in the file it
    wants keeps it; the rest take theirs in entry_id order, and when the name
    is genuinely taken (two helpers wanting one name, or a file nobody here
    owns) the helper gets `<name>-<entry_id>.yaml`, or keeps its current file
    if even that is taken.
    """
    files = list(files)
    currents = {f.current for f in files if f.current}
    taken = _yaml_files(directory) - currents
    targets: dict[str, str] = {}

    def claim(f: HelperFile, name: str) -> None:
        targets[f.key] = name
        taken.add(name)

    staying = [
        f for f in files if f.current and f.current == helper_filename(f.data, f.entry_id, by_name)
    ]
    for f in staying:
        assert f.current is not None
        claim(f, f.current)

    for f in sorted((f for f in files if f.key not in targets), key=lambda f: f.entry_id):
        wanted = helper_filename(f.data, f.entry_id, by_name)
        if wanted not in taken:
            claim(f, wanted)
            continue
        suffixed = f"{wanted.removesuffix('.yaml')}-{f.entry_id}.yaml"
        if suffixed not in taken:
            claim(f, suffixed)
        elif f.current and f.current not in taken:
            claim(f, f.current)
        else:
            # Nothing readable is free; a name with a random tail is.
            claim(f, f"{wanted.removesuffix('.yaml')}-{f.entry_id}-{uuid.uuid4().hex[:8]}.yaml")
    return targets


def place_helper_files(
    directory: Path, files: Iterable[HelperFile], dry_run: bool = False, by_name: bool = False
) -> list[Placement]:
    """Move, write and create helper files without ever clobbering one.

    Two phases: every file that moves is first set aside under a temporary
    name, and only then is anything written to its new name. So a swap (two
    helpers each in the other's file) or a chain of renames comes out right in
    any order, and a target that still exists at write time (which the plan
    rules out) raises instead of being overwritten.
    """
    files = list(files)
    targets = plan_helper_files(directory, files, by_name)
    placements: list[Placement] = []
    for f in files:
        new = directory / targets[f.key]
        old = directory / f.current if f.current else None
        if old is None or not old.exists():
            action: Action = "created"
            old = None
        elif old.name != new.name:
            action = "renamed"
        elif f.content is not None:
            action = "updated"
        else:
            action = "unchanged"
        placements.append(Placement(f.key, action, old, new))

    if dry_run:
        return placements

    by_key = {f.key: f for f in files}
    done: list[Placement] = []
    try:
        _apply_placements(directory, placements, by_key, done)
    except Exception as e:
        failed = [p for p in placements if p.action != "unchanged" and p not in done]
        error = PlacementError(str(e), done, failed)
        for note in getattr(e, "__notes__", []):
            error.add_note(note)
        raise error from e
    return placements


def _apply_placements(
    directory: Path,
    placements: list[Placement],
    by_key: dict[str, HelperFile],
    done: list[Placement],
) -> None:
    """The writing half of place_helper_files; appends to `done` as it goes."""
    # The plan never targets a file that stays; check anyway, before touching anything.
    vacated = {p.old.name for p in placements if p.action == "renamed" and p.old}
    for p in placements:
        if p.action in ("created", "renamed") and p.new.exists() and p.new.name not in vacated:
            raise FileExistsError(f"Refusing to overwrite {p.new} with helper {p.key}")
        if p.action == "created" and by_key[p.key].content is None:
            raise ValueError(f"{p.key}: {p.new} is new but has nothing to write")

    directory.mkdir(parents=True, exist_ok=True)
    tag = uuid.uuid4().hex[:8]
    aside: dict[str, Path] = {}
    for p in placements:
        if p.action == "renamed":
            assert p.old is not None
            tmp = directory / f".{p.old.name}.{tag}.ha-sync-tmp"
            os.replace(p.old, tmp)
            aside[p.key] = tmp

    try:
        for p in placements:
            f = by_key[p.key]
            if p.action == "unchanged":
                continue
            if p.action == "renamed":
                tmp = aside[p.key]
                if p.new.exists():
                    # Only a concurrent writer gets here; the except below puts it back.
                    raise FileExistsError(f"Refusing to overwrite {p.new}; {f.key} is in {tmp}")
                if f.content is not None:
                    dump_yaml(f.content, p.new)
                    tmp.unlink()
                else:
                    os.replace(tmp, p.new)
            else:
                assert f.content is not None
                dump_yaml(f.content, p.new)
            done.append(p)
    except Exception as e:
        # Put every helper still set aside back where it was, so none is left
        # hidden in a dotfile that the next sync would read as a deletion.
        stranded = []
        for p in placements:
            tmp = aside.get(p.key)
            if tmp is None or not tmp.exists():
                continue
            assert p.old is not None
            if p.old.exists():
                stranded.append(str(tmp))
            else:
                os.replace(tmp, p.old)
        if stranded:
            e.add_note(f"Helpers left in temporary files: {', '.join(stranded)}")
        raise
