"""Reads that fail, filenames that collide, flows with several steps, renames.

Each of these used to lose data quietly: an unreadable helper went missing from
the remote side (and was then created again on push, or its file deleted on
pull), a new automation was written over another's file, a later options-flow
step was submitted empty, and a rename deleted before it created.
"""

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

import ha_sync.client as client_module
from ha_sync.cli import app
from ha_sync.client import (
    HAAPIError,
    HAClient,
    RemoteReadError,
    gather_limited,
    read_config_entry_helpers,
)
from ha_sync.sync.automations import AutomationSyncer
from ha_sync.sync.base import DiffItem
from ha_sync.sync.config_entries import ConfigEntrySyncer
from ha_sync.sync.helpers import HELPER_TYPES, HelperSyncer
from ha_sync.sync.scenes import SceneSyncer
from ha_sync.sync.scripts import ScriptSyncer
from ha_sync.sync.templates import TemplateSyncer
from ha_sync.utils import dump_yaml, load_yaml

from . import test_sync_convergence as convergence
from .conftest import MockSyncConfig
from .test_sync_convergence import (
    E1,
    E2,
    SENSOR,
    _files,
    _git_commit,
    _remote_helper,
    _template_client,
    _write,
)

# The CLI fixtures of the convergence tests (registered as `run` and `wide_console`)
cli_run = convergence.run
cli_wide_console = convergence.wide_console


@pytest.fixture(autouse=True)
def no_retry_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "RETRY_DELAYS", (0.0, 0.0))


def _http_error(status: int) -> HAAPIError:
    return HAAPIError(httpx.Response(status, json={"message": f"status {status}"}))


def _entries(domain: str, *ids: str, **extra: Any) -> list[dict[str, Any]]:
    return [
        {"entry_id": i, "title": f"Helper {i}", "domain": domain, "supports_options": True, **extra}
        for i in ids
    ]


def _entry_client(domain: str, ids: list[str], read: Any) -> MagicMock:
    client = MagicMock()
    client.get_config_entries = AsyncMock(return_value=_entries(domain, *ids))
    client.get_config_entry_options = AsyncMock(side_effect=read)
    client.get_entity_registry = AsyncMock(return_value=[])
    return client


# --- 1. a read that fails is an error, not a missing helper ---------------------------


@pytest.mark.asyncio
async def test_failing_options_read_raises_instead_of_dropping_the_helper(
    sync_config: MockSyncConfig,
) -> None:
    async def read(entry_id: str) -> dict[str, Any]:
        if entry_id == "bad":
            raise _http_error(500)
        return {"entry_id": entry_id, "step_id": "init", "source": "sensor.x"}

    syncer = ConfigEntrySyncer(
        _entry_client("integration", ["good", "bad"], read), sync_config, "integration"
    )  # type: ignore[arg-type]

    with pytest.raises(RemoteReadError) as exc:
        await syncer.get_remote_entities()
    assert "bad" in exc.value.message
    assert "HTTP 500" in exc.value.message
    assert exc.value.exit_code != 0


@pytest.mark.asyncio
async def test_transient_read_failure_is_retried() -> None:
    calls: dict[str, int] = {}

    async def read(entry_id: str) -> dict[str, Any]:
        calls[entry_id] = calls.get(entry_id, 0) + 1
        if calls[entry_id] == 1:
            raise httpx.ReadTimeout("slow")
        if calls[entry_id] == 2:
            raise _http_error(503)
        return {"entry_id": entry_id, "step_id": "init"}

    client = _entry_client("integration", ["a"], read)
    helpers = await read_config_entry_helpers(client, "integration")  # type: ignore[arg-type]

    assert helpers == [{"entry_id": "a", "step_id": "init", "name": "Helper a"}]
    assert calls == {"a": 3}


@pytest.mark.asyncio
async def test_non_transient_failure_is_not_retried() -> None:
    read = AsyncMock(side_effect=_http_error(500))
    client = _entry_client("integration", ["a"], read)

    with pytest.raises(RemoteReadError):
        await read_config_entry_helpers(client, "integration")  # type: ignore[arg-type]
    assert read.await_count == 1


@pytest.mark.asyncio
async def test_entry_without_options_flow_is_skipped_not_an_error() -> None:
    client = MagicMock()
    client.get_config_entries = AsyncMock(
        return_value=_entries("integration", "a")
        + _entries("integration", "no_flow", supports_options=False)
    )
    client.get_config_entry_options = AsyncMock(
        side_effect=lambda entry_id: {"entry_id": entry_id, "step_id": "init"}
    )

    helpers = await read_config_entry_helpers(client, "integration")  # type: ignore[arg-type]

    assert [h["entry_id"] for h in helpers] == ["a"]
    client.get_config_entry_options.assert_awaited_once_with("a")


@pytest.mark.asyncio
async def test_template_syncer_read_failure_raises(sync_config: MockSyncConfig) -> None:
    """Template/group helpers read through the client; the same rule holds."""
    http = _flow_transport({"t1": None})  # no such flow: 404 on start
    client = HAClient("http://ha.test", "token")
    client._http_client = http
    client._config_entries_cache = _entries("template", "t1")
    client._entity_registry_cache = []
    syncer = TemplateSyncer(client, sync_config)

    with pytest.raises(RemoteReadError):
        await syncer.get_remote_entities()


@pytest.mark.asyncio
async def test_failing_automation_read_raises_but_404_is_skipped(
    sync_config: MockSyncConfig,
) -> None:
    async def read(auto_id: str) -> dict[str, Any]:
        if auto_id == "yaml_defined":
            return {}  # the client's answer to a 404
        if auto_id == "broken":
            raise _http_error(500)
        return {"id": auto_id, "alias": auto_id}

    client = MagicMock()
    client.get_automations = AsyncMock(return_value=["ok", "yaml_defined"])
    client.get_automation_config = AsyncMock(side_effect=read)
    client.get_automation_live_configs = AsyncMock(return_value={})
    syncer = AutomationSyncer(client, sync_config)  # type: ignore[arg-type]
    assert set(await syncer.get_remote_entities()) == {"ok"}

    client.get_automations = AsyncMock(return_value=["ok", "broken"])
    with pytest.raises(RemoteReadError):
        await syncer.get_remote_entities()


def _git_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"],
        cwd=path,
        check=True,
    )


def test_pull_with_a_failing_read_exits_nonzero_and_keeps_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: the unread helper looked deleted in HA, and pull deleted its file."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("HA_URL=http://ha.test\nHA_TOKEN=t\n")
    helper = tmp_path / "helpers" / "integration" / "energy.yaml"
    helper.parent.mkdir(parents=True)
    dump_yaml({"entry_id": "e1", "id": "sensor.energy", "name": "Energy"}, helper)
    _git_repo(tmp_path)

    client = MagicMock(spec=HAClient)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.get_config_entries = AsyncMock(return_value=_entries("integration", "e1"))
    client.get_config_entry_options = AsyncMock(side_effect=_http_error(500))
    client.get_entity_registry = AsyncMock(return_value=[])

    with patch("ha_sync.cli.HAClient", return_value=client):
        result = CliRunner().invoke(app, ["pull", "helpers/integration/", "--yes"])

    assert result.exit_code == 1
    assert "Could not read 1 integration helper(s)" in result.output
    assert helper.exists()


# --- 2. a new entity never takes another's file -----------------------------------------


@pytest.mark.asyncio
async def test_new_automation_with_a_taken_alias_gets_a_suffixed_file(
    sync_config: MockSyncConfig,
) -> None:
    mine = {"id": "x", "alias": "Door", "description": "mine", "triggers": [], "actions": []}
    dump_yaml(mine, sync_config.automations_path / "door.yaml")
    new = {"id": "y", "alias": "Door", "description": "from the UI", "triggers": [], "actions": []}
    syncer = AutomationSyncer(MagicMock(), sync_config)  # type: ignore[arg-type]

    # A three-way pull passes only what changed remotely: just the new one.
    await syncer.pull(remote={"y": new})

    assert load_yaml(sync_config.automations_path / "door.yaml")["id"] == "x"
    assert load_yaml(sync_config.automations_path / "door-y.yaml")["id"] == "y"


@pytest.mark.asyncio
async def test_two_new_automations_with_one_alias_get_two_files(
    sync_config: MockSyncConfig,
) -> None:
    syncer = AutomationSyncer(MagicMock(), sync_config)  # type: ignore[arg-type]
    await syncer.pull(remote={"a": {"id": "a", "alias": "Same"}, "b": {"id": "b", "alias": "Same"}})

    files = {p.name: load_yaml(p)["id"] for p in sync_config.automations_path.glob("*.yaml")}
    assert files == {"same.yaml": "a", "same-b.yaml": "b"}


@pytest.mark.asyncio
async def test_new_scene_with_a_taken_name_gets_a_suffixed_file(
    sync_config: MockSyncConfig,
) -> None:
    dump_yaml({"id": "1", "name": "Movie", "entities": {}}, sync_config.scenes_path / "movie.yaml")
    syncer = SceneSyncer(MagicMock(), sync_config)  # type: ignore[arg-type]

    await syncer.pull(remote={"2": {"id": "2", "name": "Movie", "entities": {}}})

    assert load_yaml(sync_config.scenes_path / "movie.yaml")["id"] == "1"
    assert load_yaml(sync_config.scenes_path / "movie-2.yaml")["id"] == "2"


@pytest.mark.asyncio
async def test_new_script_never_overwrites_a_file_being_renamed(
    sync_config: MockSyncConfig,
) -> None:
    """scripts/a.yaml holding id b is a rename in progress; a remote `a` must not replace it."""
    dump_yaml({"id": "b", "alias": "Renamed"}, sync_config.scripts_path / "a.yaml")
    syncer = ScriptSyncer(MagicMock(), sync_config)  # type: ignore[arg-type]

    await syncer.pull(remote={"a": {"alias": "Original"}})

    assert load_yaml(sync_config.scripts_path / "a.yaml")["id"] == "b"
    assert load_yaml(sync_config.scripts_path / "a-a.yaml")["id"] == "a"


@pytest.mark.asyncio
async def test_new_input_helper_never_overwrites_a_file_being_renamed(
    sync_config: MockSyncConfig,
) -> None:
    path = sync_config.helpers_path / "input_boolean"
    path.mkdir(parents=True)
    dump_yaml({"id": "night_mode", "name": "Night mode"}, path / "night.yaml")
    syncer = HelperSyncer(MagicMock(), sync_config)  # type: ignore[arg-type]

    await syncer.pull(
        remote={"input_boolean/night": {"type": "input_boolean", "id": "night", "name": "Night"}}
    )

    assert load_yaml(path / "night.yaml")["id"] == "night_mode"
    assert load_yaml(path / "night-night.yaml")["id"] == "night"


# --- 3. options flows with more than one step -----------------------------------------

# What HA answers for a generic_thermostat options flow (shapes taken from a
# live instance): `init` with last_step false, then `presets` with last_step true.

INIT_SCHEMA = [
    {"name": "ac_mode", "required": True, "selector": {"boolean": {}}},
    {"name": "heater", "required": True, "selector": {"entity": {}}},
    {"name": "cold_tolerance", "required": True, "default": 0.3, "selector": {"number": {}}},
    {"name": "keep_alive", "required": False, "optional": True, "selector": {"duration": {}}},
]
PRESET_NAMES = ["away_temp", "comfort_temp", "eco_temp", "home_temp", "sleep_temp"]


def _with_values(schema: list[dict[str, Any]], values: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for field in schema:
        field = dict(field)
        if field["name"] in values:
            field["description"] = {"suggested_value": values[field["name"]]}
        out.append(field)
    return out


class FakeOptionsFlows:
    """An HA options flow endpoint for multi-step (and single-step) helpers.

    `entries` maps entry_id to its stored options, by step; None means HA has
    no such entry. Options are only written when the last step is submitted,
    like SchemaOptionsFlowHandler. Every request is recorded.
    """

    def __init__(self, entries: dict[str, dict[str, dict[str, Any]] | None]) -> None:
        self.entries = entries
        self.flows: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str, Any]] = []
        self.saved: dict[str, dict[str, dict[str, Any]]] = {}

    def _steps(self, entry_id: str) -> list[str]:
        stored = self.entries[entry_id]
        assert stored is not None
        return list(stored)

    def _form(self, flow_id: str) -> dict[str, Any]:
        flow = self.flows[flow_id]
        steps = self._steps(flow["entry_id"])
        step = steps[flow["index"]]
        working = flow["working"][step]
        if step == "init":
            schema = _with_values(INIT_SCHEMA, working)
        else:
            schema = _with_values(
                [{"name": n, "required": False, "optional": True} for n in PRESET_NAMES], working
            )
        return {
            "type": "form",
            "flow_id": flow_id,
            "handler": flow["entry_id"],
            "step_id": step,
            "data_schema": schema,
            "errors": None,
            "last_step": flow["index"] == len(steps) - 1,
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        self.requests.append((request.method, path, body))
        base = "/api/config/config_entries/options/flow"
        if request.method == "POST" and path == base:
            entry_id = body["handler"]
            if self.entries.get(entry_id) is None:
                return httpx.Response(404, json={"message": "Invalid handler specified"})
            flow_id = f"flow{len(self.flows)}"
            stored = self.entries[entry_id]
            assert stored is not None
            self.flows[flow_id] = {
                "entry_id": entry_id,
                "index": 0,
                "working": {k: dict(v) for k, v in stored.items()},
            }
            return httpx.Response(200, json=self._form(flow_id))
        flow_id = path.rsplit("/", 1)[-1]
        if request.method == "DELETE":
            self.flows.pop(flow_id, None)
            return httpx.Response(200, json={"message": "Flow aborted"})
        flow = self.flows[flow_id]
        steps = self._steps(flow["entry_id"])
        # Like SchemaFlow: optional fields left out of the submission are cleared.
        flow["working"][steps[flow["index"]]] = dict(body)
        if flow["index"] == len(steps) - 1:
            self.saved[flow["entry_id"]] = flow["working"]
            del self.flows[flow_id]
            return httpx.Response(200, json={"type": "create_entry", "flow_id": flow_id})
        flow["index"] += 1
        return httpx.Response(200, json=self._form(flow_id))


def _flow_transport(entries: dict[str, dict[str, dict[str, Any]] | None]) -> httpx.AsyncClient:
    fake = FakeOptionsFlows(entries)
    http = httpx.AsyncClient(base_url="http://ha.test", transport=httpx.MockTransport(fake.handle))
    http.fake = fake  # type: ignore[attr-defined]
    return http


def _flow_client(entries: dict[str, dict[str, dict[str, Any]] | None]) -> tuple[HAClient, Any]:
    client = HAClient("http://ha.test", "token")
    http = _flow_transport(entries)
    client._http_client = http
    return client, http.fake  # type: ignore[attr-defined]


THERMOSTAT = {
    "init": {"ac_mode": False, "heater": "switch.heater", "cold_tolerance": 0.3},
    "presets": {"away_temp": 16.0, "home_temp": 21.0},
}


@pytest.mark.asyncio
async def test_reading_a_multi_step_flow_reads_every_step_and_saves_nothing() -> None:
    client, fake = _flow_client({"t": THERMOSTAT})

    config = await client.get_config_entry_options("t")

    assert config == {
        "entry_id": "t",
        "step_id": "init",
        "ac_mode": False,
        "heater": "switch.heater",
        "cold_tolerance": 0.3,
        "steps": {"presets": {"away_temp": 16.0, "home_temp": 21.0}},
    }
    # init was submitted with its own current values, the last step never, then aborted
    submits = [r for r in fake.requests if r[0] == "POST" and r[1].endswith("flow0")]
    assert submits == [("POST", submits[0][1], THERMOSTAT["init"])]
    assert fake.requests[-1][0] == "DELETE"
    assert fake.saved == {} and fake.flows == {}


@pytest.mark.asyncio
async def test_reading_a_single_step_flow_submits_nothing() -> None:
    client, fake = _flow_client({"s": {"init": {"heater": "switch.h"}}})

    config = await client.get_config_entry_options("s")

    assert "steps" not in config
    assert [r[0] for r in fake.requests] == ["POST", "DELETE"]


@pytest.mark.asyncio
async def test_push_without_steps_in_the_file_keeps_the_later_steps() -> None:
    """An old file (no `steps`) must not clear the presets set in the UI."""
    client, fake = _flow_client({"t": THERMOSTAT})
    local = {
        "entry_id": "t",
        "step_id": "init",
        "ac_mode": True,
        "heater": "switch.heater",
        "cold_tolerance": 0.3,
    }

    await client.update_config_entry("t", local)

    assert fake.saved["t"]["init"]["ac_mode"] is True
    assert fake.saved["t"]["presets"] == {"away_temp": 16.0, "home_temp": 21.0}


@pytest.mark.asyncio
async def test_push_with_steps_in_the_file_sets_them_exactly() -> None:
    client, fake = _flow_client({"t": THERMOSTAT})
    local = {
        "entry_id": "t",
        "step_id": "init",
        **THERMOSTAT["init"],
        "steps": {"presets": {"away_temp": 15.0, "eco_temp": 18.0}},
    }

    await client.update_config_entry("t", local)

    assert fake.saved["t"]["init"] == THERMOSTAT["init"]
    # home_temp left out of the file is cleared, as the file is the step's whole state
    assert fake.saved["t"]["presets"] == {"away_temp": 15.0, "eco_temp": 18.0}


@pytest.mark.asyncio
async def test_multi_step_round_trip_changes_nothing() -> None:
    client, fake = _flow_client({"t": THERMOSTAT})

    config = await client.get_config_entry_options("t")
    await client.update_config_entry("t", {**config, "name": "Thermostat"})

    assert fake.saved["t"] == THERMOSTAT


@pytest.mark.asyncio
async def test_multi_step_helper_round_trips_through_the_syncer(
    sync_config: MockSyncConfig,
) -> None:
    """Pull writes `steps`, a diff against HA is clean, and an edit to it is pushed."""
    client, fake = _flow_client({"t": THERMOSTAT})
    client.get_config_entries = AsyncMock(  # type: ignore[method-assign]
        return_value=_entries("generic_thermostat", "t")
    )
    client.get_entity_registry = AsyncMock(  # type: ignore[method-assign]
        return_value=[{"entity_id": "climate.t", "config_entry_id": "t"}]
    )
    syncer = ConfigEntrySyncer(client, sync_config, "generic_thermostat")

    await syncer.pull()
    (path,) = syncer.local_path.glob("*.yaml")
    data = load_yaml(path)
    assert data["steps"] == {"presets": {"away_temp": 16.0, "home_temp": 21.0}}
    assert await syncer.diff() == []

    data["steps"]["presets"]["sleep_temp"] = 17.0
    dump_yaml(data, path)
    diff = await syncer.diff()
    assert [d.status for d in diff] == ["modified"]
    result = await syncer.push(diff_items=diff)

    assert not result.errors
    assert fake.saved["t"]["presets"] == {"away_temp": 16.0, "home_temp": 21.0, "sleep_temp": 17.0}


# --- 4. reads run concurrently, and only for the files asked about -----------------------


@pytest.mark.asyncio
async def test_gather_limited_keeps_order_and_the_limit() -> None:
    running = 0
    peak = 0

    async def work(i: int) -> int:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.001)
        running -= 1
        if i == 5:
            raise ValueError("five")
        return i * 2

    results = await gather_limited(work, range(30), limit=4)

    assert peak == 4
    assert results[:5] == [0, 2, 4, 6, 8]
    assert isinstance(results[5], ValueError)


@pytest.mark.asyncio
async def test_only_automations_that_differ_from_their_file_are_read_over_rest(
    sync_config: MockSyncConfig,
) -> None:
    same = {"id": "same", "alias": "Same", "triggers": [], "actions": []}
    dump_yaml(same, sync_config.automations_path / "same.yaml")
    dump_yaml({"id": "changed", "alias": "Old"}, sync_config.automations_path / "changed.yaml")
    rest = {
        "same": same,
        "changed": {"id": "changed", "alias": "New"},
        "new": {"id": "new", "alias": "New one"},
        "packaged": {},  # defined outside automations.yaml: REST 404s it
    }
    client = MagicMock()
    client.get_automations = AsyncMock(return_value=list(rest))
    client.get_automation_live_configs = AsyncMock(
        return_value={
            "same": dict(same),
            "changed": {"id": "changed", "alias": "New"},
            "new": {"id": "new", "alias": "New one"},
            "packaged": {"id": "packaged", "alias": "From a package"},
        }
    )
    client.get_automation_config = AsyncMock(side_effect=lambda i: rest[i])
    syncer = AutomationSyncer(client, sync_config)  # type: ignore[arg-type]

    remote = await syncer.get_remote_entities()

    assert list(remote) == ["same", "changed", "new"]
    assert remote["changed"]["alias"] == "New"
    read_over_rest = {c.args[0] for c in client.get_automation_config.await_args_list}
    assert read_over_rest == {"changed", "new", "packaged"}


@pytest.mark.asyncio
async def test_file_filter_reads_only_the_named_automation(sync_config: MockSyncConfig) -> None:
    dump_yaml({"id": "a", "alias": "A"}, sync_config.automations_path / "a.yaml")
    dump_yaml({"id": "b", "alias": "B"}, sync_config.automations_path / "b.yaml")
    client = MagicMock()
    client.get_automations = AsyncMock(return_value=["a", "b", "c"])
    client.get_automation_config = AsyncMock(side_effect=lambda i: {"id": i, "alias": i.upper()})
    client.get_automation_live_configs = AsyncMock(return_value={})
    syncer = AutomationSyncer(client, sync_config)  # type: ignore[arg-type]

    syncer.limit_remote_to_files([sync_config.automations_path / "a.yaml"])
    assert set(await syncer.get_remote_entities()) == {"a"}
    client.get_automation_config.assert_awaited_once_with("a")

    # A directory (or anything else that isn't one file) reads everything.
    syncer.limit_remote_to_files([sync_config.automations_path])
    assert set(await syncer.get_remote_entities()) == {"a", "b", "c"}


@pytest.mark.asyncio
async def test_file_filter_reads_only_the_named_config_entry(sync_config: MockSyncConfig) -> None:
    path = sync_config.helpers_path / "integration"
    path.mkdir(parents=True)
    dump_yaml({"entry_id": "e1", "name": "One"}, path / "one.yaml")
    client = _entry_client(
        "integration", ["e1", "e2"], lambda i: {"entry_id": i, "step_id": "init"}
    )
    syncer = ConfigEntrySyncer(client, sync_config, "integration")  # type: ignore[arg-type]

    syncer.limit_remote_to_files([path / "one.yaml"])

    assert set(await syncer.get_remote_entities()) == {"e1"}
    client.get_config_entry_options.assert_awaited_once_with("e1")


@pytest.mark.asyncio
async def test_limited_pull_never_deletes_what_it_did_not_read(
    sync_config: MockSyncConfig,
) -> None:
    dump_yaml({"id": "a", "alias": "A"}, sync_config.automations_path / "a.yaml")
    dump_yaml({"id": "b", "alias": "B"}, sync_config.automations_path / "b.yaml")
    client = MagicMock()
    client.get_automations = AsyncMock(return_value=["a", "b"])
    client.get_automation_config = AsyncMock(side_effect=lambda i: {"id": i, "alias": i.upper()})
    client.get_automation_live_configs = AsyncMock(return_value={})
    syncer = AutomationSyncer(client, sync_config)  # type: ignore[arg-type]

    syncer.limit_remote_to_files([sync_config.automations_path / "a.yaml"])
    result = await syncer.pull(sync_deletions=True)

    assert result.deleted == []
    assert (sync_config.automations_path / "b.yaml").exists()


@pytest.mark.asyncio
async def test_limited_push_reads_everything(sync_config: MockSyncConfig) -> None:
    """push(force=True) would otherwise create every helper it did not read."""
    path = sync_config.helpers_path / "integration"
    path.mkdir(parents=True)
    dump_yaml({"entry_id": "e1", "name": "Helper e1"}, path / "one.yaml")
    dump_yaml({"entry_id": "e2", "name": "Helper e2"}, path / "two.yaml")
    client = _entry_client(
        "integration", ["e1", "e2"], lambda i: {"entry_id": i, "step_id": "init"}
    )
    client.create_config_entry = AsyncMock()
    client.update_config_entry = AsyncMock()
    syncer = ConfigEntrySyncer(client, sync_config, "integration")  # type: ignore[arg-type]

    syncer.limit_remote_to_files([path / "one.yaml"])
    result = await syncer.push(force=True)

    assert not result.errors
    client.create_config_entry.assert_not_awaited()


@pytest.mark.asyncio
async def test_push_refuses_to_create_an_entry_ha_already_has(
    sync_config: MockSyncConfig,
) -> None:
    """The duplicate a lost read used to produce: 'added' locally, present in HA."""
    path = sync_config.helpers_path / "integration"
    path.mkdir(parents=True)
    dump_yaml({"entry_id": "e1", "name": "Energy"}, path / "energy.yaml")
    client = MagicMock()
    client.get_config_entries = AsyncMock(return_value=_entries("integration", "e1"))
    client.get_entity_registry = AsyncMock(return_value=[])
    client.create_config_entry = AsyncMock()
    syncer = ConfigEntrySyncer(client, sync_config, "integration")  # type: ignore[arg-type]

    result = await syncer.push(
        diff_items=[DiffItem(entity_id="e1", status="added", file_path="energy.yaml")]
    )

    client.create_config_entry.assert_not_awaited()
    assert result.errors and "not creating a duplicate" in result.errors[0][1]


# --- 5. renames create before they delete ----------------------------------------------


def _script_rename(sync_config: MockSyncConfig) -> tuple[ScriptSyncer, MagicMock, list[str]]:
    dump_yaml({"id": "new", "alias": "S", "sequence": []}, sync_config.scripts_path / "old.yaml")
    order: list[str] = []
    client = MagicMock()
    client.save_script_config = AsyncMock(side_effect=lambda i, c: order.append(f"save {i}"))
    client.delete_script = AsyncMock(side_effect=lambda i: order.append(f"delete {i}"))
    client.reload_scripts = AsyncMock()
    return ScriptSyncer(client, sync_config), client, order  # type: ignore[arg-type]


_RENAME = [DiffItem(entity_id="old", status="renamed", new_id="new")]


@pytest.mark.asyncio
async def test_script_rename_creates_before_it_deletes(sync_config: MockSyncConfig) -> None:
    syncer, _client, order = _script_rename(sync_config)

    result = await syncer.push(diff_items=_RENAME)

    assert order == ["save new", "delete old"]
    assert result.renamed == [("old", "new")]
    assert (sync_config.scripts_path / "new.yaml").exists()


@pytest.mark.asyncio
async def test_failed_script_create_deletes_nothing(sync_config: MockSyncConfig) -> None:
    syncer, client, _order = _script_rename(sync_config)
    client.save_script_config = AsyncMock(side_effect=_http_error(400))

    result = await syncer.push(diff_items=_RENAME)

    client.delete_script.assert_not_awaited()
    assert result.errors
    assert (sync_config.scripts_path / "old.yaml").exists()


def _input_rename(
    sync_config: MockSyncConfig, created_id: str
) -> tuple[HelperSyncer, MagicMock, list[str]]:
    path = sync_config.helpers_path / "input_boolean"
    path.mkdir(parents=True)
    dump_yaml({"id": "night_mode", "name": "Night mode"}, path / "night.yaml")
    order: list[str] = []
    client = MagicMock()
    for helper_type in HELPER_TYPES:
        setattr(client, f"get_{helper_type}s", AsyncMock(return_value=[]))
    client.get_input_booleans = AsyncMock(return_value=[{"id": "night", "name": "Night"}])

    async def create(config: dict[str, Any]) -> dict[str, Any]:
        order.append("create")
        return {**config, "id": created_id}

    client.create_input_boolean = AsyncMock(side_effect=create)
    client.delete_input_boolean = AsyncMock(side_effect=lambda i: order.append(f"delete {i}"))
    client.reload_helpers = AsyncMock()
    return HelperSyncer(client, sync_config), client, order  # type: ignore[arg-type]


_INPUT_RENAME = [
    DiffItem(entity_id="input_boolean/night", status="renamed", new_id="input_boolean/night_mode")
]


@pytest.mark.asyncio
async def test_input_helper_rename_creates_before_it_deletes(
    sync_config: MockSyncConfig,
) -> None:
    syncer, _client, order = _input_rename(sync_config, created_id="night_mode")

    result = await syncer.push(diff_items=_INPUT_RENAME)

    assert order == ["create", "delete night"]
    assert not result.errors
    assert (sync_config.helpers_path / "input_boolean" / "night_mode.yaml").exists()


@pytest.mark.asyncio
async def test_input_helper_rename_to_an_id_ha_wont_give_is_undone(
    sync_config: MockSyncConfig,
) -> None:
    """HA derives the id from the name; a mismatch removes the new helper, keeps the old."""
    syncer, _client, order = _input_rename(sync_config, created_id="night_mode_2")

    result = await syncer.push(diff_items=_INPUT_RENAME)

    assert order == ["create", "delete night_mode_2"]
    assert result.errors and "night_mode_2" in result.errors[0][1]
    assert (sync_config.helpers_path / "input_boolean" / "night.yaml").exists()


@pytest.mark.asyncio
async def test_input_helper_rename_diffs_as_one_rename(sync_config: MockSyncConfig) -> None:
    """The new id is the rename's, not also an added helper."""
    syncer, _client, _order = _input_rename(sync_config, created_id="night_mode")

    items = await syncer.diff()

    assert [(i.status, i.entity_id, i.new_id) for i in items] == [
        ("renamed", "input_boolean/night", "input_boolean/night_mode")
    ]


@pytest.mark.asyncio
async def test_input_helper_rename_creates_once(sync_config: MockSyncConfig) -> None:
    syncer, client, order = _input_rename(sync_config, created_id="night_mode")

    result = await syncer.push(diff_items=await syncer.diff())

    assert order == ["create", "delete night"]
    assert client.create_input_boolean.await_count == 1
    assert not result.errors


@pytest.mark.asyncio
async def test_input_helper_rename_listed_as_added_too_creates_once(
    sync_config: MockSyncConfig,
) -> None:
    """A diff that also lists the new id as added doesn't create it a second time."""
    syncer, client, order = _input_rename(sync_config, created_id="night_mode")
    added = DiffItem(entity_id="input_boolean/night_mode", status="added")

    result = await syncer.push(diff_items=[*_INPUT_RENAME, added])

    assert order == ["create", "delete night"]
    assert client.create_input_boolean.await_count == 1
    assert not result.errors


# --- review round 2 -----------------------------------------------------------


def test_filtered_read_includes_the_id_the_file_had_at_head(
    temp_sync_dir: Path, sync_config: MockSyncConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`id: a` -> `id: a2`: HA still has `a`, and must be read to see the rename."""
    monkeypatch.chdir(temp_sync_dir)
    path = Path("automations/a.yaml")
    dump_yaml({"id": "a", "alias": "A"}, path)
    _git_commit(temp_sync_dir)
    dump_yaml({"id": "a2", "alias": "A"}, path)
    syncer = AutomationSyncer(MagicMock(), sync_config)  # type: ignore[arg-type]

    syncer.limit_remote_to_files([path])

    assert syncer._remote_ids == {"a", "a2"}
    assert syncer.previous_ids(path) == {"a"}


def _limited_client(*remote: dict[str, Any]) -> MagicMock:
    """_template_client, reading only the entries asked for (as HA's client does)."""
    client = _template_client(*remote)
    helpers = [_remote_helper(data) for data in remote]
    client.get_template_helpers = AsyncMock(
        side_effect=lambda entry_ids=None: [
            dict(h) for h in helpers if entry_ids is None or h["entry_id"] in entry_ids
        ]
    )
    return client


def _swap(temp_sync_dir: Path) -> None:
    """gaby_where.yaml holds e1 (sensor.douwe_where) and douwe_where.yaml e2: they swap."""
    _write(temp_sync_dir, "gaby_where.yaml", E1)
    _write(temp_sync_dir, "douwe_where.yaml", E2)
    _git_commit(temp_sync_dir)


def test_filtered_diff_never_reports_an_unread_helper_deleted(
    temp_sync_dir: Path, cli_run: Any
) -> None:
    _swap(temp_sync_dir)

    result = cli_run(_limited_client(E1, E2), "diff", str(SENSOR / "gaby_where.yaml"))

    assert result.exit_code == 0, result.output
    assert "deleted" not in result.output


def test_filtered_pull_never_deletes_an_unread_helpers_file(
    temp_sync_dir: Path, cli_run: Any
) -> None:
    _swap(temp_sync_dir)

    result = cli_run(_limited_client(E1, E2), "pull", str(SENSOR / "gaby_where.yaml"), "--yes")

    assert result.exit_code == 0, result.output
    assert sorted(_files(temp_sync_dir).values()) == ["e1", "e2"]


def test_read_error_never_claims_nothing_was_changed() -> None:
    message = RemoteReadError("script config(s)", [("x", _http_error(500))]).message
    assert "these script config(s) were not changed" in message
    assert "anything" not in message.split("\n")[0]


@pytest.mark.asyncio
async def test_options_flow_that_opens_with_an_abort_is_a_read_error() -> None:
    requests: list[tuple[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(
                200, json={"type": "abort", "flow_id": "f1", "reason": "not_supported"}
            )
        return httpx.Response(404, json={"message": "gone"})

    client = HAClient("http://ha.test", "token")
    client._http_client = httpx.AsyncClient(
        base_url="http://ha.test", transport=httpx.MockTransport(handle)
    )
    client._config_entries_cache = _entries("integration", "e1")

    with pytest.raises(RemoteReadError) as exc:
        await read_config_entry_helpers(client, "integration")
    assert "not_supported" in exc.value.message
    assert ("DELETE", "/api/config/config_entries/options/flow/f1") in requests


@pytest.mark.asyncio
async def test_input_helper_rename_says_when_the_stray_helper_is_left_behind(
    sync_config: MockSyncConfig,
) -> None:
    syncer, client, _order = _input_rename(sync_config, created_id="night_mode_2")
    client.delete_input_boolean = AsyncMock(side_effect=_http_error(500))

    result = await syncer.push(diff_items=_INPUT_RENAME)

    message = result.errors[0][1]
    assert "left in HA and needs deleting" in message
    assert "Nothing was changed" not in message


def test_diff_display_hides_bookkeeping_and_key_order(capsys: pytest.CaptureFixture[str]) -> None:
    from ha_sync.cli import _print_yaml_diff

    _print_yaml_diff(
        {"entry_id": "e", "id": "climate.t", "name": "T", "heater": "s", "_filename": "t.yaml"},
        {"entry_id": "e", "heater": "s", "steps": {"presets": {}}, "name": "T", "id": "climate.t"},
        "base",
        "remote",
    )

    out = capsys.readouterr().out
    changed = [
        line for line in out.splitlines() if line[:1] in "+-" and line[:3] not in ("+++", "---")
    ]
    assert changed == ["+steps:", "+  presets: {}"]
