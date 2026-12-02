"""Where config entry helper files live, and that no move ever loses one.

Helper files are named after their entity id (see helper_filename). Moving a
repo from display-name files to id files means renames, and a rename must never
land on a file another helper still lives in: the integration helpers
`grid_energy.yaml` / `solar_energy.yaml` each held the other's entry, and a
blind write lost one of them.
"""

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from ha_sync.sync.config_entries import ConfigEntrySyncer
from ha_sync.sync.groups import GroupSyncer
from ha_sync.sync.helper_files import (
    HelperFile,
    PlacementError,
    helper_filename,
    place_helper_files,
    primary_entity,
)
from ha_sync.sync.templates import TemplateSyncer
from ha_sync.utils import dump_yaml, load_yaml

from .conftest import MockSyncConfig

GRID = {
    "entry_id": "grid",
    "id": "sensor.grid_energy",
    "name": "Grid Energy",
    "source": "sensor.grid_power",
}
SOLAR = {
    "entry_id": "solar",
    "id": "sensor.solar_energy",
    "name": "Solar Energy",
    "source": "sensor.solar_power",
}


def _integration_dir(base: Path) -> Path:
    path = base / "helpers" / "integration"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _swapped(base: Path) -> Path:
    """grid_energy.yaml holds SOLAR's entry and solar_energy.yaml GRID's."""
    path = _integration_dir(base)
    dump_yaml(SOLAR, path / "grid_energy.yaml")
    dump_yaml(GRID, path / "solar_energy.yaml")
    return path


def _files(path: Path) -> dict[str, str | None]:
    """Each yaml file in `path` -> the entry_id it holds."""
    return {p.name: load_yaml(p).get("entry_id") for p in sorted(path.glob("*.yaml"))}


def _syncer(config: MockSyncConfig, domain: str = "integration") -> ConfigEntrySyncer:
    return ConfigEntrySyncer(MagicMock(), config, domain)  # type: ignore[arg-type]


# --- pull --------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [["grid", "solar"], ["solar", "grid"]])
async def test_pull_swaps_two_files_without_losing_either(
    temp_sync_dir: Path, sync_config: MockSyncConfig, order: list[str]
) -> None:
    path = _swapped(temp_sync_dir)
    by_id = {"grid": GRID, "solar": {**SOLAR, "source": "sensor.solar_power_2"}}
    remote = {entry_id: dict(by_id[entry_id]) for entry_id in order}

    result = await _syncer(sync_config).pull(remote=remote)

    assert not result.errors
    assert _files(path) == {"grid_energy.yaml": "grid", "solar_energy.yaml": "solar"}
    assert load_yaml(path / "solar_energy.yaml")["source"] == "sensor.solar_power_2"
    assert load_yaml(path / "grid_energy.yaml")["source"] == "sensor.grid_power"
    assert not list(path.glob(".*"))  # no temp files left behind


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [GRID, SOLAR])
async def test_three_way_subset_pull_keeps_the_other_helpers_file(
    temp_sync_dir: Path, sync_config: MockSyncConfig, changed: dict[str, Any]
) -> None:
    """A three-way pull passes only what changed in HA. The helper that didn't
    change still owns its file, so the changed one must not be written over it."""
    path = _swapped(temp_sync_dir)
    remote = {changed["entry_id"]: {**changed, "round": 2}}

    result = await _syncer(sync_config).pull(remote=remote)

    assert not result.errors
    held = _files(path)
    assert sorted(held.values()) == ["grid", "solar"]  # nothing lost, nothing doubled
    other = "solar" if changed is GRID else "grid"
    other_file = "grid_energy.yaml" if other == "solar" else "solar_energy.yaml"
    assert held[other_file] == other  # untouched, still where it was
    changed_file = next(name for name, eid in held.items() if eid == changed["entry_id"])
    assert load_yaml(path / changed_file)["round"] == 2


@pytest.mark.asyncio
async def test_rename_pass_then_subset_pull_converges(
    temp_sync_dir: Path, sync_config: MockSyncConfig
) -> None:
    """What pull and sync do: files move to their own ids first, then the
    remote change lands in the right file."""
    path = _swapped(temp_sync_dir)
    syncer = _syncer(sync_config)

    moves = syncer.rename_files_to_ids()
    assert {(old.name, new.name) for old, new in moves} == {
        ("grid_energy.yaml", "solar_energy.yaml"),
        ("solar_energy.yaml", "grid_energy.yaml"),
    }
    await syncer.pull(remote={"grid": {**GRID, "round": 2}})

    assert _files(path) == {"grid_energy.yaml": "grid", "solar_energy.yaml": "solar"}
    assert load_yaml(path / "grid_energy.yaml")["round"] == 2
    assert "round" not in load_yaml(path / "solar_energy.yaml")


@pytest.mark.asyncio
async def test_new_remote_helper_never_lands_on_an_existing_file(
    temp_sync_dir: Path, sync_config: MockSyncConfig
) -> None:
    """foo.yaml belongs to a helper HA no longer has (an orphan); next to it a
    file without an entry_id yet. A new helper whose id says foo gets its own."""
    path = _integration_dir(temp_sync_dir)
    dump_yaml({"entry_id": "gone", "id": "sensor.foo", "name": "Old"}, path / "foo.yaml")
    dump_yaml({"name": "Draft", "source": "sensor.x"}, path / "bar.yaml")
    remote = {
        "new1": {"entry_id": "new1", "id": "sensor.foo", "name": "Foo"},
        "new2": {"entry_id": "new2", "id": "sensor.bar", "name": "Bar"},
    }

    result = await _syncer(sync_config).pull(remote=remote)

    assert sorted(result.created) == ["new1", "new2"]
    assert load_yaml(path / "foo.yaml")["entry_id"] == "gone"
    assert load_yaml(path / "bar.yaml") == {"name": "Draft", "source": "sensor.x"}
    assert load_yaml(path / "foo-new1.yaml")["entry_id"] == "new1"
    assert load_yaml(path / "bar-new2.yaml")["entry_id"] == "new2"


@pytest.mark.asyncio
async def test_pull_dry_run_touches_nothing(
    temp_sync_dir: Path, sync_config: MockSyncConfig
) -> None:
    path = _swapped(temp_sync_dir)
    before = {p.name: p.read_text() for p in path.iterdir()}

    result = await _syncer(sync_config).pull(remote={"grid": GRID, "solar": SOLAR}, dry_run=True)

    assert sorted(eid for eid, _ in result.renamed) == ["grid", "solar"]
    assert {p.name: p.read_text() for p in path.iterdir()} == before


# --- the one-off rename pass --------------------------------------------------


def test_rename_pass_moves_display_name_files_to_ids(
    temp_sync_dir: Path, sync_config: MockSyncConfig
) -> None:
    path = _integration_dir(temp_sync_dir)
    dump_yaml({"entry_id": "a", "id": "sensor.douwe_where", "name": "Douwe"}, path / "douwe.yaml")
    dump_yaml(
        {"entry_id": "b", "id": "sensor.douwe_where_2cb5", "name": "Douwe"},
        path / "douwe-b.yaml",
    )
    dump_yaml({"entry_id": "c", "name": "No Id Yet"}, path / "no_id_yet.yaml")
    dump_yaml({"name": "Draft"}, path / "sensor_where.yaml")  # no entry_id: stays
    syncer = _syncer(sync_config)

    planned = syncer.rename_files_to_ids(dry_run=True)
    assert (path / "douwe.yaml").exists()  # a dry run moves nothing

    moves = syncer.rename_files_to_ids()

    assert moves == planned
    assert _files(path) == {
        "douwe_where.yaml": "a",
        "douwe_where_2cb5.yaml": "b",
        "no_id_yet.yaml": "c",
        "sensor_where.yaml": None,  # no entry_id yet: never moved
    }
    assert syncer.rename_files_to_ids() == []  # converged


def test_rename_pass_include_limits_what_moves(
    temp_sync_dir: Path, sync_config: MockSyncConfig
) -> None:
    path = _swapped(temp_sync_dir)
    dump_yaml({"entry_id": "x", "id": "sensor.xx", "name": "X"}, path / "x.yaml")
    syncer = _syncer(sync_config)

    moves = syncer.rename_files_to_ids(include=lambda p: p.name == "x.yaml")

    assert [(o.name, n.name) for o, n in moves] == [("x.yaml", "xx.yaml")]
    # The swapped pair stays put (and nothing was written over it).
    assert _files(path) == {
        "grid_energy.yaml": "solar",
        "solar_energy.yaml": "grid",
        "xx.yaml": "x",
    }


def test_rename_pass_suffixes_a_genuine_collision(
    temp_sync_dir: Path, sync_config: MockSyncConfig
) -> None:
    """Two entity ids with one object id (sensor.x, number.x) both want x.yaml."""
    path = temp_sync_dir / "helpers" / "integration"
    path.mkdir(parents=True)
    dump_yaml({"entry_id": "b", "id": "number.x", "name": "X number"}, path / "x_number.yaml")
    dump_yaml({"entry_id": "a", "id": "sensor.x", "name": "X"}, path / "x.yaml")

    _syncer(sync_config, "integration").rename_files_to_ids()

    assert _files(path) == {"x.yaml": "a", "x-b.yaml": "b"}


def test_place_refuses_to_overwrite_a_file_that_appeared(tmp_path: Path) -> None:
    """The plan never targets a file that stays; if one appears anyway, nothing moves."""
    dump_yaml({"entry_id": "a"}, tmp_path / "old.yaml")
    files = [HelperFile("a", "a", {"id": "sensor.new"}, "old.yaml")]
    placements = place_helper_files(tmp_path, files, dry_run=True)
    assert placements[0].new.name == "new.yaml"
    dump_yaml({"entry_id": "z"}, tmp_path / "new.yaml")
    # Re-planned with new.yaml on disk: suffixed, not overwritten.
    place_helper_files(tmp_path, files)
    assert load_yaml(tmp_path / "new.yaml") == {"entry_id": "z"}
    assert load_yaml(tmp_path / "new-a.yaml") == {"entry_id": "a"}


# --- push --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_create_lands_beside_an_existing_file_and_expands_the_id(
    temp_sync_dir: Path, sync_config: MockSyncConfig
) -> None:
    path = _integration_dir(temp_sync_dir)
    dump_yaml({"entry_id": "other", "id": "sensor.foo", "name": "Foo"}, path / "foo.yaml")
    dump_yaml({"entry_id": "draft", "id": "foo", "name": "Foo 2"}, path / "draft.yaml")
    client = MagicMock()
    client.get_config_entries = AsyncMock(
        return_value=[{"entry_id": "other", "title": "Foo", "domain": "integration"}]
    )
    client.get_config_entry_options = AsyncMock(return_value={"entry_id": "other"})
    client.get_entity_registry = AsyncMock(return_value=[])
    client.create_config_entry = AsyncMock(return_value="created")
    client.update_config_entry = AsyncMock()
    syncer = ConfigEntrySyncer(client, sync_config, "integration")  # type: ignore[arg-type]

    result = await syncer.push(force=True)

    assert not result.errors
    assert load_yaml(path / "foo.yaml")["entry_id"] == "other"
    created = load_yaml(path / "foo-created.yaml")
    assert created["entry_id"] == "created"
    assert created["id"] == "sensor.foo"
    assert not (path / "draft.yaml").exists()


@pytest.mark.asyncio
async def test_push_of_a_changed_id_moves_the_file(
    temp_sync_dir: Path, sync_config: MockSyncConfig
) -> None:
    path = _integration_dir(temp_sync_dir)
    dump_yaml({"entry_id": "e1", "id": "sensor.new_name", "name": "N"}, path / "old_name.yaml")
    client = MagicMock()
    client.get_config_entries = AsyncMock(
        return_value=[{"entry_id": "e1", "title": "N", "domain": "integration"}]
    )
    client.get_config_entry_options = AsyncMock(return_value={"entry_id": "e1"})
    client.get_entity_registry = AsyncMock(
        return_value=[{"entity_id": "sensor.old_name", "config_entry_id": "e1"}]
    )
    client.update_config_entry = AsyncMock()
    client.update_entity_registry = AsyncMock(return_value={})
    syncer = ConfigEntrySyncer(client, sync_config, "integration")  # type: ignore[arg-type]

    result = await syncer.push(force=True)

    assert not result.errors
    client.update_entity_registry.assert_awaited_once_with(
        "sensor.old_name", new_entity_id="sensor.new_name"
    )
    assert _files(path) == {"new_name.yaml": "e1"}


# --- template and group helpers ----------------------------------------------


def _template_client(helpers: list[dict[str, Any]], registry: list[dict[str, Any]]) -> MagicMock:
    client = MagicMock()
    client.get_template_helpers = AsyncMock(return_value=helpers)
    client.get_group_helpers = AsyncMock(return_value=helpers)
    client.get_entity_registry = AsyncMock(return_value=registry)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "syncer_class,kind", [(TemplateSyncer, "template"), (GroupSyncer, "group")]
)
async def test_template_and_group_helpers_are_named_by_id(
    temp_sync_dir: Path, sync_config: MockSyncConfig, syncer_class: type, kind: str
) -> None:
    helpers = [
        {"entry_id": "e1", "step_id": "sensor", "name": "Douwe", "state": "{{ 1 }}"},
        {"entry_id": "e2", "step_id": "sensor", "name": "Douwe", "state": "{{ 2 }}"},
    ]
    registry = [
        {"entity_id": "sensor.douwe_where", "config_entry_id": "e1"},
        {"entity_id": "sensor.douwe_where_2cb5", "config_entry_id": "e2"},
    ]
    syncer = syncer_class(_template_client(helpers, registry), sync_config)
    path = temp_sync_dir / "helpers" / kind / "sensor"

    result = await syncer.pull()

    assert not result.errors
    assert _files(path) == {"douwe_where.yaml": "e1", "douwe_where_2cb5.yaml": "e2"}


@pytest.mark.asyncio
async def test_template_swap_and_rename_pass(
    temp_sync_dir: Path, sync_config: MockSyncConfig
) -> None:
    path = temp_sync_dir / "helpers" / "template" / "sensor"
    path.mkdir(parents=True)
    a = {"entry_id": "a", "id": "sensor.aa", "name": "A", "state": "{{ 1 }}"}
    b = {"entry_id": "b", "id": "sensor.bb", "name": "B", "state": "{{ 2 }}"}
    dump_yaml(a, path / "bb.yaml")
    dump_yaml(b, path / "old_b.yaml")
    other = temp_sync_dir / "helpers" / "template" / "binary_sensor"
    other.mkdir(parents=True)
    dump_yaml({"entry_id": "c", "id": "binary_sensor.aa", "state": "x"}, other / "c.yaml")
    syncer = TemplateSyncer(_template_client([], []), sync_config)  # type: ignore[arg-type]

    # Only b changed in HA: a's file is not b's to take.
    await syncer.pull(remote={"sensor/b": {"subtype": "sensor", **b, "state": "{{ 3 }}"}})
    held = _files(path)
    assert sorted(held.values()) == ["a", "b"]
    assert held["bb.yaml"] == "a"

    syncer.rename_files_to_ids()
    assert _files(path) == {"aa.yaml": "a", "bb.yaml": "b"}
    assert load_yaml(path / "bb.yaml")["state"] == "{{ 3 }}"
    # Per subtype directory: binary_sensor.aa is its own aa.yaml.
    assert _files(other) == {"aa.yaml": "c"}


# --- which entity names a helper with several ---------------------------------


def test_primary_entity_prefers_unique_id_then_domain() -> None:
    select = {"entity_id": "select.meter", "unique_id": "e1"}
    peak = {"entity_id": "sensor.meter_peak", "unique_id": "e1_peak"}
    offpeak = {"entity_id": "sensor.meter_offpeak", "unique_id": "e1_offpeak"}

    assert primary_entity([peak, offpeak, select], "e1", "sensor") is select
    assert primary_entity([select, peak], "other", "sensor") is peak
    assert primary_entity([select, peak], "other", None) is select
    assert primary_entity([], "e1", "sensor") is None


@pytest.mark.asyncio
async def test_multi_entity_helper_id_does_not_follow_registry_order(
    temp_sync_dir: Path, sync_config: MockSyncConfig
) -> None:
    def client(registry: list[dict[str, Any]]) -> MagicMock:
        c = MagicMock()
        c.get_config_entries = AsyncMock(
            return_value=[{"entry_id": "e1", "title": "Meter", "domain": "utility_meter"}]
        )
        c.get_config_entry_options = AsyncMock(return_value={"entry_id": "e1"})
        c.get_entity_registry = AsyncMock(
            return_value=[{**e, "config_entry_id": "e1"} for e in registry]
        )
        return c

    sensor = {"entity_id": "sensor.meter", "unique_id": "e1"}
    select = {"entity_id": "select.meter_tariff", "unique_id": "e1_select"}
    for registry in ([sensor, select], [select, sensor]):
        syncer = ConfigEntrySyncer(client(registry), sync_config, "utility_meter")  # type: ignore[arg-type]
        remote = await syncer.get_remote_entities()
        assert remote["e1"]["id"] == "sensor.meter"


# --- the CLI's idea of a file name --------------------------------------------


def test_file_path_fn_names_a_new_remote_helper_like_pull_will(
    temp_sync_dir: Path, sync_config: MockSyncConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ha_sync.cli import _get_file_path_fn

    monkeypatch.chdir(temp_sync_dir)
    syncer = _syncer(sync_config)
    fp = _get_file_path_fn(syncer, {}, {"e1": {"entry_id": "e1", "id": "sensor.foo", "name": "F"}})
    assert fp is not None
    assert fp("e1") == "helpers/integration/foo.yaml"

    template = TemplateSyncer(MagicMock(), sync_config)  # type: ignore[arg-type]
    remote = {"sensor/e1": {"subtype": "sensor", "entry_id": "e1", "id": "sensor.bar"}}
    fp = _get_file_path_fn(template, {}, remote)
    assert fp is not None
    assert fp("sensor/e1") == "helpers/template/sensor/bar.yaml"


def test_switch_as_x_is_named_by_display_name(tmp_path: Path) -> None:
    """A switch_as_x entity id names the device it wraps; its name says what it is."""
    data = {"id": "light.hall_lights_relay_switch_0", "name": "Hall Lights"}
    assert helper_filename(data, "E1") == "hall_lights_relay_switch_0.yaml"
    assert helper_filename(data, "E1", by_name=True) == "hall_lights.yaml"

    (tmp_path / "hall_lights.yaml").write_text("entry_id: E1\n")
    files = [HelperFile("E1", "E1", data, current="hall_lights.yaml")]
    placements = place_helper_files(tmp_path, files, by_name=True)
    assert [p.action for p in placements] == ["unchanged"]
    assert (tmp_path / "hall_lights.yaml").exists()


def test_place_restores_set_aside_files_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write failing midway puts the helpers back instead of leaving them in dotfiles."""
    import ha_sync.sync.helper_files as helper_files

    dump_yaml({"entry_id": "A", "v": 1}, tmp_path / "a.yaml")
    dump_yaml({"entry_id": "B", "v": 2}, tmp_path / "b.yaml")
    files = [
        HelperFile("A", "A", {"id": "sensor.b"}, "a.yaml", {"entry_id": "A", "v": 1}),
        HelperFile("B", "B", {"id": "sensor.a"}, "b.yaml", {"entry_id": "B", "v": 2}),
    ]

    def boom(*_: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(helper_files, "dump_yaml", boom)
    with pytest.raises(PlacementError) as raised:
        place_helper_files(tmp_path, files)
    assert isinstance(raised.value.__cause__, OSError)
    assert raised.value.done == []
    assert sorted(p.key for p in raised.value.failed) == ["A", "B"]
    assert sorted(f.name for f in tmp_path.iterdir()) == ["a.yaml", "b.yaml"]
    assert load_yaml(tmp_path / "a.yaml") == {"entry_id": "A", "v": 1}
