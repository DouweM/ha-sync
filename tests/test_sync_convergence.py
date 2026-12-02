"""Pull, push and sync agree on what changed, and nothing moves unannounced.

- A diff and the pull it previews compare through the same model, so a sync
  converges: a dry run right after it is clean.
- The rename pass that moves config entry helper files to their ids runs for
  push as well as pull and sync, listed in the preview and confirmed first.
- A path filter finds a helper by its current file or the file it's moving to.
- Placement and rename errors name only what failed, and never end in a
  traceback.
"""

import subprocess
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typer.testing import CliRunner

import ha_sync.cli as cli
import ha_sync.sync.base as sync_base
import ha_sync.sync.config_entries as sync_config_entries
import ha_sync.sync.helper_files as helper_files
from ha_sync.cli import _compute_syncer_three_way, app
from ha_sync.sync.base import ConfigEntryBasedSyncer
from ha_sync.sync.config_entries import ConfigEntrySyncer
from ha_sync.sync.helper_files import PlacementError
from ha_sync.sync.helpers import HelperSyncer
from ha_sync.sync.templates import TemplateSyncer
from ha_sync.utils import dump_yaml, load_yaml

from .conftest import MockSyncConfig

runner = CliRunner()

SENSOR = Path("helpers/template/sensor")


@pytest.fixture(autouse=True)
def wide_console(monkeypatch: pytest.MonkeyPatch) -> None:
    """Long paths on one line, so the output can be searched."""
    for module in (cli, sync_base, sync_config_entries):
        monkeypatch.setattr(module.console, "_width", 400)


# --- 1. the diff normalises what pull would never write ----------------------


def _helper_syncer(config: MockSyncConfig) -> HelperSyncer:
    return HelperSyncer(MagicMock(), config)  # type: ignore[arg-type]


def test_helper_defaults_ha_fills_in_are_not_a_remote_change(
    sync_config: MockSyncConfig,
) -> None:
    """HA's list adds `min: 0` / `mode: text` to an input_text and
    `maximum: null` to a counter. The file without them means the same."""
    text = {"type": "input_text", "id": "next_flight_time", "name": "Next Flight Time", "max": 255}
    counter = {
        "type": "counter",
        "id": "visits",
        "name": "Visits",
        "initial": 0,
        "minimum": 0,
        "step": 1,
        "restore": True,
    }
    base = {"input_text/next_flight_time": text, "counter/visits": counter}
    remote = {
        "input_text/next_flight_time": {**text, "min": 0, "mode": "text"},
        "counter/visits": {**counter, "maximum": None},
    }

    result, _ = _compute_syncer_three_way(_helper_syncer(sync_config), base, deepcopy(base), remote)

    assert not result.has_changes


def test_a_real_helper_change_is_still_a_remote_change(sync_config: MockSyncConfig) -> None:
    text = {"type": "input_text", "id": "x", "name": "X", "max": 255}
    remote = {"input_text/x": {**text, "max": 100, "min": 0, "mode": "text"}}

    result, _ = _compute_syncer_three_way(
        _helper_syncer(sync_config), {"input_text/x": text}, {"input_text/x": text}, remote
    )

    assert [item.entity_id for item in result.remote_only] == ["input_text/x"]


@pytest.mark.asyncio
async def test_helper_pull_agrees_with_the_diff(
    temp_sync_dir: Path, sync_config: MockSyncConfig
) -> None:
    """What the diff no longer lists, pull indeed doesn't write."""
    path = temp_sync_dir / "helpers" / "input_text" / "x.yaml"
    path.parent.mkdir(parents=True)
    dump_yaml({"id": "x", "name": "X", "max": 255}, path)
    before = path.read_text()
    remote = {"input_text/x": {"type": "input_text", "id": "x", "name": "X", "max": 255}}
    remote["input_text/x"] |= {"min": 0, "mode": "text"}

    result = await _helper_syncer(sync_config).pull(remote=remote)

    assert not result.has_changes
    assert path.read_text() == before


# --- CLI scenarios on template helpers ---------------------------------------

E1 = {"entry_id": "e1", "id": "sensor.douwe_where", "name": "Douwe", "state": "{{ 1 }}"}
E2 = {"entry_id": "e2", "id": "sensor.gaby_where", "name": "Gaby", "state": "{{ 1 }}"}
GONE = {"entry_id": "e3", "id": "sensor.gone", "name": "Gone", "state": "{{ 1 }}"}


def _write(base: Path, filename: str, data: dict[str, Any]) -> Path:
    path = base / SENSOR / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    dump_yaml(data, path)
    return path


def _remote_helper(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k != "id"} | {"step_id": "sensor"}


def _template_client(*remote: dict[str, Any]) -> MagicMock:
    helpers = [_remote_helper(data) for data in remote]
    client = MagicMock()
    client.get_template_helpers = AsyncMock(side_effect=lambda *_: deepcopy(helpers))
    client.get_entity_registry = AsyncMock(
        return_value=[
            {"entity_id": data["id"], "config_entry_id": data["entry_id"]} for data in remote
        ]
    )
    client.get_config_entries = AsyncMock(
        return_value=[{"entry_id": data["entry_id"], "title": data["name"]} for data in remote]
    )
    client.update_template_helper = AsyncMock()
    client.update_config_entry_title = AsyncMock()
    client.update_entity_registry = AsyncMock(return_value={})
    return client


@pytest.fixture
def run(
    temp_sync_dir: Path, sync_config: MockSyncConfig, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Any]:
    """`run(client, *args)` invokes the CLI in the sync dir against `client`."""
    monkeypatch.chdir(temp_sync_dir)

    def invoke(client: MagicMock, *args: str) -> Any:
        with (
            patch("ha_sync.cli.get_config", return_value=sync_config),
            patch("ha_sync.cli.HAClient") as ha_client,
        ):
            ha_client.return_value.__aenter__ = AsyncMock(return_value=client)
            ha_client.return_value.__aexit__ = AsyncMock(return_value=None)
            return runner.invoke(app, list(args))

    yield invoke


def _git_commit(path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)

    if not (path / ".git").exists():
        git("init", "-q")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base", "--allow-empty")


def _files(base: Path) -> dict[str, str]:
    """Each file in the sensor dir -> the entry_id it holds."""
    return {p.name: load_yaml(p)["entry_id"] for p in sorted((base / SENSOR).glob("*.yaml"))}


# --- 2. push runs the rename pass, previewed ---------------------------------


def test_push_lists_and_confirms_renames_before_moving(temp_sync_dir: Path, run: Any) -> None:
    _write(temp_sync_dir, "douwe.yaml", {**E1, "state": "{{ 2 }}"})
    _write(temp_sync_dir, "gaby.yaml", E2)
    client = _template_client(E1, E2)

    result = run(client, "push", str(SENSOR / "douwe.yaml"), "--yes")

    assert result.exit_code == 0, result.output
    out = result.output
    old, new = SENSOR / "douwe.yaml", SENSOR / "douwe_where.yaml"
    preview = out.index("Local files to rename")
    assert f"R {old} -> {new}" in out[preview:]
    # The update is shown where it lands.
    assert f"update {old} -> {new}" in out
    assert preview < out.index("Renamed")
    assert out.count("Renamed") == 1  # the push itself moves nothing more
    client.update_template_helper.assert_awaited_once()
    # The filter named douwe.yaml only: gaby.yaml stays.
    assert _files(temp_sync_dir) == {"douwe_where.yaml": "e1", "gaby.yaml": "e2"}


def test_push_with_only_renames_moves_files_and_pushes_nothing(
    temp_sync_dir: Path, run: Any
) -> None:
    _write(temp_sync_dir, "douwe.yaml", E1)
    client = _template_client(E1)

    result = run(client, "push", "helpers/template/", "--yes")

    assert result.exit_code == 0, result.output
    assert "Renamed" in result.output
    assert _files(temp_sync_dir) == {"douwe_where.yaml": "e1"}
    client.update_template_helper.assert_not_awaited()


def test_push_dry_run_lists_renames_and_moves_nothing(temp_sync_dir: Path, run: Any) -> None:
    _write(temp_sync_dir, "douwe.yaml", E1)

    result = run(_template_client(E1), "push", "helpers/template/", "--dry-run")

    assert result.exit_code == 0, result.output
    assert f"R {SENSOR / 'douwe.yaml'} -> {SENSOR / 'douwe_where.yaml'}" in result.output
    assert _files(temp_sync_dir) == {"douwe.yaml": "e1"}


# --- 3, 4 and 7: three-way pull ----------------------------------------------


def test_filter_naming_the_file_to_be_matches_the_old_file(temp_sync_dir: Path, run: Any) -> None:
    """Before the rename pass `douwe_where.yaml` is still `douwe.yaml`; the
    filter finds it, the preview shows where the write lands, and nothing
    outside the filter moves or counts."""
    _write(temp_sync_dir, "douwe.yaml", E1)
    _write(temp_sync_dir, "gaby.yaml", E2)  # would move too, without a filter
    _git_commit(temp_sync_dir)
    _write(temp_sync_dir, "gone.yaml", GONE)  # new here, not in HA, outside the filter
    client = _template_client({**E1, "state": "{{ 2 }}"}, {**E2, "state": "{{ 2 }}"})

    result = run(client, "pull", str(SENSOR / "douwe_where.yaml"), "--yes")

    assert result.exit_code == 0, result.output
    out = result.output
    old, new = SENSOR / "douwe.yaml", SENSOR / "douwe_where.yaml"
    assert f"R {old} -> {new}" in out
    assert f"modified {old} -> {new}" in out
    assert "gaby" not in out
    assert "not in HA" not in out
    assert _files(temp_sync_dir) == {
        "douwe_where.yaml": "e1",
        "gaby.yaml": "e2",
        "gone.yaml": "e3",
    }
    assert load_yaml(temp_sync_dir / new)["state"] == "{{ 2 }}"
    assert load_yaml(temp_sync_dir / SENSOR / "gaby.yaml")["state"] == "{{ 1 }}"


def test_subset_pull_counts_only_files_within_the_pulled_paths(
    temp_sync_dir: Path, run: Any
) -> None:
    _write(temp_sync_dir, "douwe_where.yaml", E1)
    _write(temp_sync_dir, "gaby_where.yaml", E2)
    _git_commit(temp_sync_dir)
    # Local files HA doesn't have (yet): one in sensor/, one beside it.
    _write(temp_sync_dir, "gone.yaml", GONE)
    other = temp_sync_dir / "helpers" / "template" / "binary_sensor" / "gone_too.yaml"
    other.parent.mkdir(parents=True)
    dump_yaml({"entry_id": "e4", "name": "Gone too", "state": "{{ 1 }}"}, other)

    client = _template_client({**E1, "state": "{{ 2 }}"}, E2)
    one = run(client, "pull", str(SENSOR / "douwe_where.yaml"), "--yes")
    assert one.exit_code == 0, one.output
    assert "Updated" in one.output
    assert "not in HA" not in one.output

    client = _template_client({**E1, "state": "{{ 2 }}"}, {**E2, "state": "{{ 2 }}"})
    sensors = run(client, "pull", str(SENSOR), "--yes")
    assert sensors.exit_code == 0, sensors.output
    assert "1 local file(s) not in HA" in sensors.output


# --- 5. errors name only what failed ------------------------------------------


def _fail_on_write(monkeypatch: pytest.MonkeyPatch, nth: int) -> None:
    real = helper_files.dump_yaml
    calls = {"n": 0}

    def flaky(data: Any, path: Path) -> None:
        calls["n"] += 1
        if calls["n"] == nth:
            raise OSError("disk full")
        real(data, path)

    monkeypatch.setattr(helper_files, "dump_yaml", flaky)


@pytest.mark.asyncio
async def test_config_entry_pull_error_names_only_the_failed_helper(
    temp_sync_dir: Path, sync_config: MockSyncConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = temp_sync_dir / "helpers" / "integration"
    path.mkdir(parents=True)
    a = {"entry_id": "a", "id": "sensor.a", "name": "A", "source": "sensor.x"}
    b = {"entry_id": "b", "id": "sensor.b", "name": "B", "source": "sensor.x"}
    dump_yaml(a, path / "a.yaml")
    dump_yaml(b, path / "b.yaml")
    _fail_on_write(monkeypatch, 2)
    syncer = ConfigEntrySyncer(MagicMock(), sync_config, "integration")  # type: ignore[arg-type]

    result = await syncer.pull(
        remote={"a": {**a, "source": "sensor.y"}, "b": {**b, "source": "sensor.y"}}
    )

    assert result.updated == ["a"]
    assert [key for key, _ in result.errors] == ["b"]
    assert load_yaml(path / "a.yaml")["source"] == "sensor.y"
    assert load_yaml(path / "b.yaml")["source"] == "sensor.x"


@pytest.mark.asyncio
async def test_template_pull_error_names_only_the_failed_helper(
    temp_sync_dir: Path, sync_config: MockSyncConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(temp_sync_dir, "douwe_where.yaml", E1)
    _write(temp_sync_dir, "gaby_where.yaml", E2)
    _fail_on_write(monkeypatch, 2)
    syncer = TemplateSyncer(MagicMock(), sync_config)  # type: ignore[arg-type]
    remote = {
        f"sensor/{d['entry_id']}": {"subtype": "sensor", **d, "state": "{{ 2 }}"} for d in (E1, E2)
    }

    result = await syncer.pull(remote=remote)

    assert result.updated == ["sensor/e1"]
    assert [key for key, _ in result.errors] == ["sensor/e2"]


def test_rename_failure_is_reported_without_a_traceback(
    temp_sync_dir: Path, run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(temp_sync_dir, "douwe.yaml", E1)
    _git_commit(temp_sync_dir)
    real = ConfigEntryBasedSyncer.rename_files_to_ids

    def failing(self: ConfigEntryBasedSyncer, dry_run: bool = False, include: Any = None) -> Any:
        if dry_run:
            return real(self, dry_run=True, include=include)
        raise PlacementError("Refusing to overwrite something", [], [])

    monkeypatch.setattr(ConfigEntryBasedSyncer, "rename_files_to_ids", failing)

    result = run(_template_client(E1), "pull", "helpers/template/", "--yes")

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Error renaming template files: Refusing to overwrite something" in result.output
    assert _files(temp_sync_dir) == {"douwe.yaml": "e1"}


# --- 6. two-way pull outside git ----------------------------------------------


def test_two_way_pull_lists_the_moves_and_honours_the_filter(temp_sync_dir: Path, run: Any) -> None:
    _write(temp_sync_dir, "douwe.yaml", E1)
    _write(temp_sync_dir, "gaby.yaml", E2)
    client = _template_client({**E1, "state": "{{ 2 }}"}, {**E2, "state": "{{ 2 }}"})

    with patch("ha_sync.cli.is_git_repo", return_value=False):
        dry = run(client, "pull", str(SENSOR / "douwe.yaml"), "--dry-run")
        assert dry.exit_code == 0, dry.output
        assert _files(temp_sync_dir) == {"douwe.yaml": "e1", "gaby.yaml": "e2"}

        result = run(client, "pull", str(SENSOR / "douwe.yaml"), "--yes")

    assert result.exit_code == 0, result.output
    old, new = SENSOR / "douwe.yaml", SENSOR / "douwe_where.yaml"
    for out in (dry.output, result.output):
        assert f"R {old} -> {new}" in out
        assert f"update {old} -> {new}" in out
    assert result.output.count("Renamed") == 1
    assert _files(temp_sync_dir) == {"douwe_where.yaml": "e1", "gaby.yaml": "e2"}
    assert load_yaml(temp_sync_dir / new)["state"] == "{{ 2 }}"
    assert load_yaml(temp_sync_dir / SENSOR / "gaby.yaml")["state"] == "{{ 1 }}"


def test_removing_a_key_with_a_non_default_value_is_a_change() -> None:
    """Model defaults match HA's, so dropping `has_time: true` or a timer's
    `restore: true` still differs from HA (which keeps the value)."""
    from ha_sync.models import InputDatetime, Timer

    base = {"id": "x", "name": "X", "has_date": True}
    assert InputDatetime.normalize({**base, "has_time": True}) != InputDatetime.normalize(base)
    timer = {"id": "t", "name": "T"}
    assert Timer.normalize({**timer, "restore": True}) != Timer.normalize(timer)


def test_deleting_a_local_dashboard_removes_its_directory(tmp_path: Path) -> None:
    from ha_sync.sync.base import DiffItem
    from ha_sync.sync.dashboards import DashboardSyncer

    view_dir = tmp_path / "foo"
    view_dir.mkdir()
    (view_dir / "00_view.yaml").write_text("title: x\n")
    syncer = MagicMock(spec=DashboardSyncer)
    syncer.local_path = tmp_path
    item = DiffItem(entity_id="foo", status="deleted", file_path=str(view_dir))
    cli._delete_local_files(syncer, [item])
    assert not view_dir.exists()
