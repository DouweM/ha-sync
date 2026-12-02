"""Push does exactly what its preview shows, and nothing HA changed is reverted.

These drive the real syncers' diff() and push() against a fake HAClient (only
the client is fake), so a CLI that hands a syncer the wrong items, or none at
all and lets it re-diff, shows up as an unexpected save. Mocking diff/push
themselves is how "push <one file> pushes every changed entity" went unseen.
"""

import subprocess
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from typer.testing import CliRunner

import ha_sync.cli as cli
import ha_sync.sync.automations as sync_automations
import ha_sync.sync.base as sync_base
import ha_sync.sync.config_entries as sync_config_entries
import ha_sync.sync.dashboards as sync_dashboards
import ha_sync.sync.helpers as sync_helpers
from ha_sync.cli import _matches_filter, app
from ha_sync.config import SyncConfig
from ha_sync.utils import dump_yaml, load_yaml

runner = CliRunner()


@pytest.fixture(autouse=True)
def wide_console(monkeypatch: pytest.MonkeyPatch) -> None:
    """Long paths on one line, so the output can be searched."""
    for module in (
        cli,
        sync_base,
        sync_config_entries,
        sync_automations,
        sync_dashboards,
        sync_helpers,
    ):
        monkeypatch.setattr(module.console, "_width", 400)


class FakeHA:
    """An HAClient stand-in: every method is an AsyncMock, `get_*` lists empty
    by default; the tests set what they need."""

    def __init__(self) -> None:
        self._mocks: dict[str, AsyncMock] = {}

    def __getattr__(self, name: str) -> AsyncMock:
        if name.startswith("_"):
            raise AttributeError(name)
        if name not in self._mocks:
            default = (
                {} if name.endswith("_live_configs") else ([] if name.startswith("get_") else None)
            )
            self._mocks[name] = AsyncMock(return_value=default)
        return self._mocks[name]

    def set(self, name: str, **kwargs: Any) -> AsyncMock:
        self._mocks[name] = AsyncMock(**kwargs)
        return self._mocks[name]


@pytest.fixture
def run(temp_sync_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """`run(client, *args, input=None)` invokes the CLI in the sync dir, with
    the real config's relative paths (git HEAD is read by them)."""
    monkeypatch.chdir(temp_sync_dir)
    sync_config = SyncConfig(HA_URL="http://ha.test", HA_TOKEN="t")  # type: ignore[call-arg]

    def invoke(client: FakeHA, *args: str, input: str | None = None) -> Any:
        with (
            patch("ha_sync.cli.get_config", return_value=sync_config),
            patch("ha_sync.cli.HAClient") as ha_client,
        ):
            ha_client.return_value.__aenter__ = AsyncMock(return_value=client)
            ha_client.return_value.__aexit__ = AsyncMock(return_value=None)
            return runner.invoke(app, list(args), input=input)

    yield invoke


def _commit(path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)

    if not (path / ".git").exists():
        git("init", "-q")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base", "--allow-empty")


def _write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    dump_yaml(data, path)


def _edit(path: Path, **changes: Any) -> None:
    dump_yaml({**load_yaml(path), **changes}, path)


def _saved(mock: AsyncMock) -> list[str]:
    return [call.args[0] for call in mock.await_args_list]


# --- automations ---------------------------------------------------------------


def _auto(auto_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": auto_id,
        "alias": auto_id.upper(),
        "description": "",
        "triggers": [],
        "conditions": [],
        "actions": [],
        "mode": "single",
        **extra,
    }


def _automations(base: Path, remote: dict[str, dict[str, Any]], *ids: str) -> FakeHA:
    """Commit automation files for `ids` (as HA has them), and serve `remote`."""
    for auto_id in ids:
        _write(base / "automations" / f"{auto_id}.yaml", _auto(auto_id))
    _commit(base)
    return _automation_client(remote)


def _automation_client(remote: dict[str, dict[str, Any]]) -> FakeHA:
    """Serves `remote`, and keeps it as HA would: saves and deletes land in it."""
    client = FakeHA()
    client.set("get_automations", side_effect=lambda: list(remote))
    client.set("get_automation_config", side_effect=lambda i: deepcopy(remote[i]))
    client.set(
        "save_automation_config",
        side_effect=lambda i, c: remote.__setitem__(i, {"id": i, **deepcopy(c)}),
    )
    client.set("delete_automation", side_effect=lambda i: remote.pop(i))
    return client


def test_push_one_automation_pushes_only_that_one(temp_sync_dir: Path, run: Any) -> None:
    remote = {i: _auto(i) for i in "abc"}
    client = _automations(temp_sync_dir, remote, "a", "b", "c")
    for auto_id in "abc":
        _edit(temp_sync_dir / "automations" / f"{auto_id}.yaml", description="changed")

    result = run(client, "push", "automations/a.yaml", "--yes")

    assert result.exit_code == 0, result.output
    assert _saved(client.save_automation_config) == ["a"]
    assert "automations/b.yaml" not in result.output


def test_dry_run_lists_and_would_push_only_the_filtered_file(temp_sync_dir: Path, run: Any) -> None:
    remote = {i: _auto(i) for i in "ab"}
    client = _automations(temp_sync_dir, remote, "a", "b")
    for auto_id in "ab":
        _edit(temp_sync_dir / "automations" / f"{auto_id}.yaml", description="changed")

    result = run(client, "push", "automations/a.yaml", "--dry-run")

    assert result.exit_code == 0, result.output
    assert "Would update automations/a.yaml" in result.output
    assert "automations/b.yaml" not in result.output
    client.save_automation_config.assert_not_awaited()


def test_change_made_in_ha_is_listed_not_reverted(temp_sync_dir: Path, run: Any) -> None:
    remote = {i: _auto(i) for i in "ab"}
    client = _automations(temp_sync_dir, remote, "a", "b")
    _edit(temp_sync_dir / "automations" / "a.yaml", description="mine")
    remote["b"]["description"] = "edited in HA's UI"

    result = run(client, "push", "automations/", "--yes")

    # Everything else went; what was held back makes the exit code 3.
    assert result.exit_code == 3, result.output
    assert _saved(client.save_automation_config) == ["a"]
    held = result.output.index("Changed in HA since ha-sync last synced it")
    assert "automations/b.yaml" in result.output[held : result.output.index("Will be pushed")]
    assert remote["b"]["description"] == "edited in HA's UI"


def test_only_held_back_exits_3_without_no_changes(temp_sync_dir: Path, run: Any) -> None:
    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    remote["a"]["description"] = "edited in HA's UI"

    result = run(client, "push", "automations/a.yaml", "--yes")

    assert result.exit_code == 3, result.output
    assert "No changes to push" not in result.output
    # The hint never suggests losing an edit without saying so.
    assert "`ha-sync sync` takes HA's version (replacing your file)" in result.output
    client.save_automation_config.assert_not_awaited()


def test_ours_pushes_what_ha_changed_too(temp_sync_dir: Path, run: Any) -> None:
    remote = {i: _auto(i) for i in "ab"}
    client = _automations(temp_sync_dir, remote, "a", "b")
    remote["b"]["description"] = "edited in HA's UI"

    result = run(client, "push", "automations/", "--yes", "--ours")

    assert result.exit_code == 0, result.output
    assert _saved(client.save_automation_config) == ["b"]


def test_conflict_needs_ours(temp_sync_dir: Path, run: Any) -> None:
    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    _edit(temp_sync_dir / "automations" / "a.yaml", description="mine")
    remote["a"]["description"] = "theirs"

    result = run(client, "push", "automations/a.yaml", "--yes")
    assert result.exit_code == 3, result.output
    assert "Changed both in your files and in HA" in result.output
    client.save_automation_config.assert_not_awaited()

    result = run(client, "push", "automations/a.yaml", "--yes", "--ours")
    assert result.exit_code == 0, result.output
    assert _saved(client.save_automation_config) == ["a"]


def test_local_deletion_is_listed_not_pushed(temp_sync_dir: Path, run: Any) -> None:
    remote = {i: _auto(i) for i in "ab"}
    client = _automations(temp_sync_dir, remote, "a", "b")
    (temp_sync_dir / "automations" / "b.yaml").unlink()

    result = run(client, "push", "automations/", "--yes")

    assert result.exit_code == 0, result.output
    assert "Deleted locally (not pushed without --sync-deletions)" in result.output
    client.delete_automation.assert_not_awaited()


def test_failed_save_exits_1(temp_sync_dir: Path, run: Any) -> None:
    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    _edit(temp_sync_dir / "automations" / "a.yaml", description="mine")
    client.set("save_automation_config", side_effect=RuntimeError("HA said no"))

    result = run(client, "push", "automations/a.yaml", "--yes")

    assert result.exit_code == 1, result.output
    assert "HA said no" in result.output


def test_no_answer_without_yes_aborts_non_zero(temp_sync_dir: Path, run: Any) -> None:
    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    _edit(temp_sync_dir / "automations" / "a.yaml", description="mine")

    result = run(client, "push", "automations/a.yaml")  # no terminal, no --yes

    assert result.exit_code == 2, result.output
    assert "--yes" in result.output
    client.save_automation_config.assert_not_awaited()

    result = run(client, "push", "automations/a.yaml", input="n\n")
    assert result.exit_code == 2, result.output
    client.save_automation_config.assert_not_awaited()


def test_filter_matches_whole_names_not_prefixes(temp_sync_dir: Path, run: Any) -> None:
    remote = {i: _auto(i) for i in ("next_flight", "next_flight_time")}
    client = _automations(temp_sync_dir, remote, "next_flight", "next_flight_time")
    for auto_id in remote:
        _edit(temp_sync_dir / "automations" / f"{auto_id}.yaml", description="changed")

    result = run(client, "push", "automations/next_flight", "--yes")

    assert result.exit_code == 0, result.output
    assert _saved(client.save_automation_config) == ["next_flight"]


def test_alias_rename_is_in_the_preview(temp_sync_dir: Path, run: Any) -> None:
    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    _edit(temp_sync_dir / "automations" / "a.yaml", alias="Lights On")

    result = run(client, "push", "automations/a.yaml", "--yes")

    assert result.exit_code == 0, result.output
    preview = result.output[: result.output.index("Pushing")]
    assert "update automations/a.yaml -> automations/lights_on.yaml" in preview
    assert (temp_sync_dir / "automations" / "lights_on.yaml").exists()


def test_outside_git_push_is_two_way_with_a_warning(temp_sync_dir: Path, run: Any) -> None:
    remote = {"a": _auto("a")}
    _write(temp_sync_dir / "automations" / "a.yaml", _auto("a", description="mine"))
    client = FakeHA()
    client.set("get_automations", side_effect=lambda: list(remote))
    client.set("get_automation_config", side_effect=lambda i: deepcopy(remote[i]))

    result = run(client, "push", "automations/", "--yes")

    assert result.exit_code == 0, result.output
    assert "Not in a git repo" in result.output
    assert _saved(client.save_automation_config) == ["a"]


# --- scripts, and several paths at once -------------------------------------------


def _script(script_id: str, **extra: Any) -> dict[str, Any]:
    return {"alias": script_id.upper(), "sequence": [], "mode": "single", **extra}


def test_push_several_paths_with_one_unchanged(temp_sync_dir: Path, run: Any) -> None:
    """`push scripts/s1.yaml automations/a.yaml` with s1 unchanged pushes no
    script at all (an empty selection isn't "everything"), and only a."""
    scripts = {i: _script(i) for i in ("s1", "s2")}
    for script_id, data in scripts.items():
        _write(temp_sync_dir / "scripts" / f"{script_id}.yaml", {"id": script_id, **data})
    remote = {i: _auto(i) for i in "ab"}
    client = _automations(temp_sync_dir, remote, "a", "b")
    client.set("get_scripts", side_effect=lambda: list(scripts))
    client.set("get_script_config", side_effect=lambda i: deepcopy(scripts[i]))
    _edit(temp_sync_dir / "scripts" / "s2.yaml", description="changed")
    for auto_id in "ab":
        _edit(temp_sync_dir / "automations" / f"{auto_id}.yaml", description="changed")

    result = run(client, "push", "scripts/s1.yaml", "automations/a.yaml", "--yes")

    assert result.exit_code == 0, result.output
    client.save_script_config.assert_not_awaited()
    assert _saved(client.save_automation_config) == ["a"]


def test_push_one_script(temp_sync_dir: Path, run: Any) -> None:
    scripts = {i: _script(i) for i in ("s1", "s2")}
    for script_id, data in scripts.items():
        _write(temp_sync_dir / "scripts" / f"{script_id}.yaml", {"id": script_id, **data})
    _commit(temp_sync_dir)
    client = FakeHA()
    client.set("get_scripts", side_effect=lambda: list(scripts))
    client.set("get_script_config", side_effect=lambda i: deepcopy(scripts[i]))
    for script_id in scripts:
        _edit(temp_sync_dir / "scripts" / f"{script_id}.yaml", description="changed")

    result = run(client, "push", "scripts/s2.yaml", "--yes")

    assert result.exit_code == 0, result.output
    assert _saved(client.save_script_config) == ["s2"]


# --- input helpers ------------------------------------------------------------------


def test_push_one_input_helper(temp_sync_dir: Path, run: Any) -> None:
    texts = [{"id": i, "name": i.upper(), "max": 255} for i in ("t1", "t2")]
    for text in texts:
        _write(temp_sync_dir / "helpers" / "input_text" / f"{text['id']}.yaml", text)
    _commit(temp_sync_dir)
    client = FakeHA()
    client.set("get_input_texts", side_effect=lambda: deepcopy(texts))

    def update(helper_id: str, config: dict[str, Any]) -> None:
        next(t for t in texts if t["id"] == helper_id).update(deepcopy(config))

    client.set("update_input_text", side_effect=update)
    for text in texts:
        _edit(temp_sync_dir / "helpers" / "input_text" / f"{text['id']}.yaml", max=100)

    result = run(client, "push", "helpers/input_text/t1.yaml", "--yes")

    assert result.exit_code == 0, result.output
    assert _saved(client.update_input_text) == ["t1"]
    # What was pushed is recorded as it reads back: pushing again, with HA
    # now having it, finds nothing to do.
    again = run(client, "push", "helpers/input_text/t1.yaml", "--yes")
    assert again.exit_code == 0, again.output
    assert "No changes to push" in again.output
    assert len(client.update_input_text.await_args_list) == 1


# --- config entry helpers -------------------------------------------------------------


def _config_entry_client(domain: str, helpers: dict[str, dict[str, Any]]) -> FakeHA:
    """`helpers`: entry_id -> {"id", "name", **options}, as HA has them."""
    client = FakeHA()
    client.set(
        "get_config_entries",
        side_effect=lambda *_a, **_k: [
            {"entry_id": e, "title": h["name"], "domain": domain} for e, h in helpers.items()
        ],
    )
    client.set(
        "get_config_entry_options",
        side_effect=lambda e: {
            "entry_id": e,
            **{k: v for k, v in deepcopy(helpers[e]).items() if k not in ("id", "name")},
        },
    )
    client.set(
        "get_entity_registry",
        return_value=[
            {"entity_id": h["id"], "config_entry_id": e, "platform": domain}
            for e, h in helpers.items()
        ],
    )

    def update(entry_id: str, config: dict[str, Any]) -> None:
        # What HA keeps of a push: the options (the title is set apart).
        helpers[entry_id].update(
            {k: v for k, v in deepcopy(config).items() if k not in ("entry_id", "name")}
        )

    client.set("update_config_entry", side_effect=update)
    client.set("update_template_helper", side_effect=update)
    return client


def test_push_one_config_entry_helper(temp_sync_dir: Path, run: Any) -> None:
    helpers = {
        e: {"id": f"sensor.{e}", "name": e.upper(), "source": "sensor.x", "round": 2}
        for e in ("d1", "d2")
    }
    for entry_id, data in helpers.items():
        _write(
            temp_sync_dir / "helpers" / "derivative" / f"{entry_id}.yaml",
            {"entry_id": entry_id, **data},
        )
    _commit(temp_sync_dir)
    client = _config_entry_client("derivative", helpers)

    unchanged = run(client, "push", "helpers/derivative/", "--dry-run")
    assert "No changes to push" in unchanged.output, unchanged.output

    for entry_id in helpers:
        _edit(temp_sync_dir / "helpers" / "derivative" / f"{entry_id}.yaml", round=3)

    result = run(client, "push", "helpers/derivative/d2.yaml", "--yes")

    assert result.exit_code == 0, result.output
    assert _saved(client.update_config_entry) == ["d2"]
    # What was pushed is recorded as it reads back: pushing again, with HA
    # now having it, finds nothing to do.
    again = run(client, "push", "helpers/derivative/d2.yaml", "--yes")
    assert again.exit_code == 0, again.output
    assert "No changes to push" in again.output
    assert len(client.update_config_entry.await_args_list) == 1


def test_push_one_template_helper(temp_sync_dir: Path, run: Any) -> None:
    helpers = {
        e: {"id": f"sensor.{e}", "name": e.upper(), "state": "{{ 1 }}"} for e in ("e1", "e2")
    }
    for entry_id, data in helpers.items():
        _write(
            temp_sync_dir / "helpers" / "template" / "sensor" / f"{entry_id}.yaml",
            {"entry_id": entry_id, **data},
        )
    _commit(temp_sync_dir)
    client = _config_entry_client("template", helpers)
    client.set(
        "get_template_helpers",
        side_effect=lambda *_a: [
            {"entry_id": e, "name": h["name"], "state": h["state"], "step_id": "sensor"}
            for e, h in helpers.items()
        ],
    )
    for entry_id in helpers:
        _edit(
            temp_sync_dir / "helpers" / "template" / "sensor" / f"{entry_id}.yaml",
            state="{{ 2 }}",
        )

    result = run(client, "push", "helpers/template/sensor/e1.yaml", "--yes")

    assert result.exit_code == 0, result.output
    assert _saved(client.update_template_helper) == ["e1"]
    # What was pushed is recorded as it reads back: pushing again, with HA
    # now having it, finds nothing to do.
    again = run(client, "push", "helpers/template/sensor/e1.yaml", "--yes")
    assert again.exit_code == 0, again.output
    assert "No changes to push" in again.output
    assert len(client.update_template_helper.await_args_list) == 1


# --- dashboards ---------------------------------------------------------------


def _view(path: str, **extra: Any) -> dict[str, Any]:
    return {"title": path.title(), "path": path, "cards": [], **extra}


def _dashboard(base: Path, remote_views: list[dict[str, Any]]) -> FakeHA:
    """A committed `welcome` dashboard with these views, as HA has it."""
    directory = base / "dashboards" / "welcome"
    _write(
        directory / "_meta.yaml",
        {
            "title": "Welcome",
            "url_path": "dashboard-welcome",
            "show_in_sidebar": True,
            "require_admin": False,
        },
    )
    for i, view in enumerate(remote_views):
        _write(directory / f"{i:02d}_{view['path']}.yaml", {"position": i + 1, **view})
    _commit(base)
    client = FakeHA()
    client.set(
        "get_dashboards",
        return_value=[
            {
                "id": "welcome-id",
                "url_path": "dashboard-welcome",
                "title": "Welcome",
                "show_in_sidebar": True,
                "require_admin": False,
            }
        ],
    )
    client.set(
        "get_dashboard_config",
        side_effect=lambda url_path=None: (
            {"views": deepcopy(remote_views)} if url_path == "dashboard-welcome" else {}
        ),
    )
    return client


def _pushed_views(client: FakeHA) -> dict[str, list[Any]]:
    client.save_dashboard_config.assert_awaited_once()
    config, url_path = client.save_dashboard_config.await_args.args
    assert url_path == "dashboard-welcome"
    return {view["path"]: view["cards"] for view in config["views"]}


def test_push_one_dashboard_view_sends_only_that_view(temp_sync_dir: Path, run: Any) -> None:
    remote_views = [_view("a"), _view("b")]
    client = _dashboard(temp_sync_dir, remote_views)
    directory = temp_sync_dir / "dashboards" / "welcome"
    _edit(directory / "00_a.yaml", cards=[{"type": "mine-a"}])
    _edit(directory / "01_b.yaml", cards=[{"type": "mine-b"}])

    result = run(client, "push", "dashboards/welcome/00_a.yaml", "--yes")

    assert result.exit_code == 0, result.output
    assert "dashboards/welcome/01_b.yaml" not in result.output
    assert "Dashboards are saved whole" in result.output
    assert _pushed_views(client) == {"a": [{"type": "mine-a"}], "b": []}


def test_dashboard_push_keeps_a_view_changed_in_ha(temp_sync_dir: Path, run: Any) -> None:
    remote_views = [_view("a"), _view("b")]
    client = _dashboard(temp_sync_dir, remote_views)
    _edit(temp_sync_dir / "dashboards" / "welcome" / "00_a.yaml", cards=[{"type": "mine"}])
    remote_views[1]["cards"] = [{"type": "from-ha"}]

    result = run(client, "push", "dashboards/", "--yes")

    assert result.exit_code == 3, result.output
    assert "Changed in HA since ha-sync last synced it" in result.output
    assert _pushed_views(client) == {"a": [{"type": "mine"}], "b": [{"type": "from-ha"}]}


def test_dashboard_view_pull_writes_only_that_view(temp_sync_dir: Path, run: Any) -> None:
    remote_views = [_view("a"), _view("b")]
    client = _dashboard(temp_sync_dir, remote_views)
    remote_views[0]["cards"] = [{"type": "ha-a"}]
    remote_views[1]["cards"] = [{"type": "ha-b"}]

    result = run(client, "pull", "dashboards/welcome/00_a.yaml", "--yes")

    assert result.exit_code == 0, result.output
    directory = temp_sync_dir / "dashboards" / "welcome"
    assert load_yaml(directory / "00_a.yaml")["cards"] == [{"type": "ha-a"}]
    assert load_yaml(directory / "01_b.yaml")["cards"] == []


# --- sync -------------------------------------------------------------------------


def test_sync_lists_local_deletions_apart(temp_sync_dir: Path, run: Any) -> None:
    remote = {i: _auto(i) for i in "ab"}
    client = _automations(temp_sync_dir, remote, "a", "b")
    (temp_sync_dir / "automations" / "b.yaml").unlink()

    result = run(client, "sync", "automations/", "--yes")

    assert result.exit_code == 0, result.output
    out = result.output
    assert "No local changes" in out
    assert "Deleted locally (not pushed without --sync-deletions)" in out
    client.delete_automation.assert_not_awaited()


def test_sync_error_exits_1(temp_sync_dir: Path, run: Any) -> None:
    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    _edit(temp_sync_dir / "automations" / "a.yaml", description="mine")
    client.set("save_automation_config", side_effect=RuntimeError("HA said no"))

    result = run(client, "sync", "automations/", "--yes")

    assert result.exit_code == 1, result.output
    assert "Sync complete!" not in result.output


# --- the base is what ha-sync last synced, not only HEAD ----------------------


def test_push_edit_push_without_committing(temp_sync_dir: Path, run: Any) -> None:
    """Iterating on a file, push after push, needs no commit in between."""
    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    path = temp_sync_dir / "automations" / "a.yaml"

    _edit(path, description="v1")
    assert run(client, "push", "automations/a.yaml", "--yes").exit_code == 0
    _edit(path, description="v2")
    result = run(client, "push", "automations/a.yaml", "--yes")

    assert result.exit_code == 0, result.output
    assert "Changed both" not in result.output
    assert remote["a"]["description"] == "v2"
    assert _saved(client.save_automation_config) == ["a", "a"]


def test_pull_edit_push_without_committing(temp_sync_dir: Path, run: Any) -> None:
    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    remote["a"]["description"] = "from HA"

    assert run(client, "pull", "automations/", "--yes").exit_code == 0
    _edit(temp_sync_dir / "automations" / "a.yaml", description="mine")
    result = run(client, "push", "automations/", "--yes")

    assert result.exit_code == 0, result.output
    assert remote["a"]["description"] == "mine"


def test_commit_then_push_pushes(temp_sync_dir: Path, run: Any) -> None:
    """Committed before pushing: HA still has what ha-sync last pushed, so the
    committed edit is a local change, not HA's old version an HA-side one."""
    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    path = temp_sync_dir / "automations" / "a.yaml"
    _edit(path, description="v1")
    assert run(client, "push", "automations/", "--yes").exit_code == 0
    _edit(path, description="v2")
    _commit(temp_sync_dir)

    result = run(client, "push", "automations/", "--yes")

    assert result.exit_code == 0, result.output
    assert remote["a"]["description"] == "v2"


def test_ha_edit_after_the_last_push_is_still_held(temp_sync_dir: Path, run: Any) -> None:
    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    path = temp_sync_dir / "automations" / "a.yaml"
    _edit(path, description="v1")
    assert run(client, "push", "automations/", "--yes").exit_code == 0
    remote["a"]["description"] = "edited in HA's UI"

    result = run(client, "push", "automations/", "--yes")
    assert result.exit_code == 3, result.output
    assert "Changed in HA since ha-sync last synced it" in result.output

    _edit(path, description="v2")
    result = run(client, "push", "automations/", "--yes")
    assert result.exit_code == 3, result.output
    assert "Changed both in your files and in HA" in result.output
    assert remote["a"]["description"] == "edited in HA's UI"


def test_sync_records_what_it_pulled_and_pushed(temp_sync_dir: Path, run: Any) -> None:
    remote = {i: _auto(i) for i in "ab"}
    client = _automations(temp_sync_dir, remote, "a", "b")
    _edit(temp_sync_dir / "automations" / "a.yaml", description="mine")
    remote["b"]["description"] = "from HA"

    assert run(client, "sync", "automations/", "--yes").exit_code == 0
    result = run(client, "diff", "automations/")

    assert "No differences" in result.output, result.output


# --- automation ids ---------------------------------------------------------------


def test_changed_automation_id_is_a_rename(temp_sync_dir: Path, run: Any) -> None:
    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    _edit(temp_sync_dir / "automations" / "a.yaml", id="a2")

    result = run(client, "push", "automations/", "--yes")

    assert result.exit_code == 0, result.output
    assert "Deleted locally" not in result.output
    assert "rename automations/a.yaml (a -> a2)" in result.output
    assert list(remote) == ["a2"]
    client.delete_automation.assert_awaited_once_with("a")


# --- dashboards: order, collisions, metadata, sync ------------------------------


def _positions(directory: Path, **positions: int) -> None:
    for name, position in positions.items():
        path = next(directory.glob(f"[0-9][0-9]_{name}.yaml"))
        _edit(path, position=position)


def test_view_order_is_pushed(temp_sync_dir: Path, run: Any) -> None:
    client = _dashboard(temp_sync_dir, [_view("a"), _view("b")])
    directory = temp_sync_dir / "dashboards" / "welcome"
    _positions(directory, a=2, b=1)
    _edit(directory / "00_a.yaml", cards=[{"type": "mine"}])

    result = run(client, "push", "dashboards/", "--yes")

    assert result.exit_code == 0, result.output
    assert "dashboards/welcome (view order)" in result.output
    assert list(_pushed_views(client)) == ["b", "a"]
    assert _pushed_views(client)["a"] == [{"type": "mine"}]
    # The files follow the order HA now has.
    assert sorted(p.name for p in directory.glob("0*.yaml")) == ["00_b.yaml", "01_a.yaml"]


def test_view_order_keeps_a_view_only_ha_has_in_place(temp_sync_dir: Path, run: Any) -> None:
    remote_views = [_view("a"), _view("b")]
    client = _dashboard(temp_sync_dir, remote_views)
    _positions(temp_sync_dir / "dashboards" / "welcome", a=2, b=1)
    remote_views.insert(1, _view("x"))  # added in HA's UI

    result = run(client, "push", "dashboards/", "--yes")

    assert result.exit_code == 3, result.output  # x is HA's change, held
    assert list(_pushed_views(client)) == ["b", "x", "a"]


def test_colliding_views_are_refused(temp_sync_dir: Path, run: Any) -> None:
    same = {"title": "Same", "cards": []}
    client = _dashboard(temp_sync_dir, [_view("a")])
    directory = temp_sync_dir / "dashboards" / "welcome"
    _write(directory / "01_same.yaml", {"position": 2, **same})
    _write(directory / "02_same_2.yaml", {"position": 3, **same})

    result = run(client, "push", "dashboards/", "--yes")

    assert result.exit_code == 1, result.output
    assert "Not pushing dashboards/welcome" in result.output
    client.save_dashboard_config.assert_not_awaited()


def test_dashboard_metadata_is_pushed(temp_sync_dir: Path, run: Any) -> None:
    client = _dashboard(temp_sync_dir, [_view("a")])
    _edit(temp_sync_dir / "dashboards" / "welcome" / "_meta.yaml", title="Bienvenido")

    result = run(client, "push", "dashboards/", "--yes")

    assert result.exit_code == 0, result.output
    client.update_dashboard.assert_awaited_once_with("welcome-id", title="Bienvenido")


def test_sync_one_view_ours_pushes_only_that_view(temp_sync_dir: Path, run: Any) -> None:
    remote_views = [_view("a"), _view("b")]
    client = _dashboard(temp_sync_dir, remote_views)
    directory = temp_sync_dir / "dashboards" / "welcome"
    _edit(directory / "00_a.yaml", cards=[{"type": "mine-a"}])
    _edit(directory / "01_b.yaml", cards=[{"type": "mine-b"}])
    remote_views[0]["cards"] = [{"type": "ha-a"}]

    result = run(client, "sync", "dashboards/welcome/00_a.yaml", "--ours", "--yes")

    assert result.exit_code == 0, result.output
    assert _pushed_views(client) == {"a": [{"type": "mine-a"}], "b": []}


# --- review round 3: HA order, HA going back, git going back, the record --------


def _applying_dashboard(base: Path, views: list[dict[str, Any]]) -> FakeHA:
    """A `welcome` dashboard whose saves land in `views`, as HA's would."""
    client = _dashboard(base, views)

    def save(config: dict[str, Any], url_path: str | None = None) -> None:
        views[:] = deepcopy(config["views"])

    client.set("save_dashboard_config", side_effect=save)
    return client


def test_ha_reorder_survives_sync_and_the_next_push(temp_sync_dir: Path, run: Any) -> None:
    """HA keeps a stale `position` in each view it was once sent; the index
    must win, or the next push sends the old order back."""
    views = [_view(k, position=i + 1) for i, k in enumerate("abc")]
    client = _applying_dashboard(temp_sync_dir, views)
    views[:] = [views[2], views[0], views[1]]  # reordered in HA's UI

    result = run(client, "sync", "dashboards/", "--yes")
    assert result.exit_code == 0, result.output
    directory = temp_sync_dir / "dashboards" / "welcome"
    files = sorted(p.name for p in directory.glob("0*.yaml"))
    assert files == ["00_c.yaml", "01_a.yaml", "02_b.yaml"]
    assert [load_yaml(directory / f)["position"] for f in files] == [1, 2, 3]
    assert "No differences" in run(client, "diff", "dashboards/").output

    _edit(directory / "01_a.yaml", cards=[{"type": "mine"}])
    result = run(client, "push", "dashboards/", "--yes")

    assert result.exit_code == 0, result.output
    assert "view order" not in result.output
    assert [v["path"] for v in views] == ["c", "a", "b"]
    assert all("position" not in v for v in views)  # never sent to HA


def test_ha_going_back_to_head_is_an_ha_change(temp_sync_dir: Path, run: Any) -> None:
    """After a push, HA undoing it (UI undo, a restore) is not "in sync"."""
    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    _edit(temp_sync_dir / "automations" / "a.yaml", description="v1")
    assert run(client, "push", "automations/", "--yes").exit_code == 0
    remote["a"]["description"] = ""  # what HEAD has

    assert "Remote changes" in run(client, "diff", "automations/").output
    result = run(client, "push", "automations/", "--yes")
    assert result.exit_code == 3, result.output
    assert "Changed in HA since ha-sync last synced it" in result.output
    assert remote["a"]["description"] == ""


def test_checkout_after_push_is_not_a_silent_revert(temp_sync_dir: Path, run: Any) -> None:
    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    _edit(temp_sync_dir / "automations" / "a.yaml", description="v1")
    assert run(client, "push", "automations/", "--yes").exit_code == 0
    subprocess.run(["git", "checkout", "--", "."], cwd=temp_sync_dir, check=True)

    result = run(client, "push", "automations/", "--yes")
    assert result.exit_code == 3, result.output
    assert "Back at the committed version" in result.output
    assert remote["a"]["description"] == "v1"

    result = run(client, "sync", "automations/", "--yes")
    assert result.exit_code == 3, result.output
    assert remote["a"]["description"] == "v1"

    result = run(client, "push", "automations/", "--yes", "--ours")
    assert result.exit_code == 0, result.output
    assert remote["a"]["description"] == ""


def test_stash_after_push_holds_only_that_file(temp_sync_dir: Path, run: Any) -> None:
    remote = {i: _auto(i) for i in "ab"}
    client = _automations(temp_sync_dir, remote, "a", "b")
    _edit(temp_sync_dir / "automations" / "a.yaml", description="v1")
    assert run(client, "push", "automations/", "--yes").exit_code == 0
    subprocess.run(["git", "stash", "-q"], cwd=temp_sync_dir, check=True)
    _edit(temp_sync_dir / "automations" / "b.yaml", description="b1")

    result = run(client, "push", "automations/", "--yes")

    assert result.exit_code == 3, result.output
    assert remote["a"]["description"] == "v1"
    assert remote["b"]["description"] == "b1"


def test_view_back_at_head_after_push_is_held(temp_sync_dir: Path, run: Any) -> None:
    views = [_view("a"), _view("b")]
    client = _applying_dashboard(temp_sync_dir, views)
    _edit(temp_sync_dir / "dashboards" / "welcome" / "00_a.yaml", cards=[{"type": "v1"}])
    assert run(client, "push", "dashboards/", "--yes").exit_code == 0
    subprocess.run(["git", "checkout", "--", "."], cwd=temp_sync_dir, check=True)

    result = run(client, "push", "dashboards/", "--yes")

    assert result.exit_code == 3, result.output
    assert "Back at the committed version" in result.output
    assert views[0]["cards"] == [{"type": "v1"}]


def test_record_is_dropped_once_everything_agrees(temp_sync_dir: Path, run: Any) -> None:
    import json

    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    _edit(temp_sync_dir / "automations" / "a.yaml", description="v1")
    assert run(client, "push", "automations/", "--yes").exit_code == 0
    _commit(temp_sync_dir)

    assert run(client, "push", "automations/", "--yes").exit_code == 0

    (state_file,) = (temp_sync_dir / ".git" / "ha-sync").glob("*.json")
    entities = json.loads(state_file.read_text())["instances"]["http://ha.test"]
    assert not any(entities.values())


def test_duplicate_views_sync_does_not_claim_in_sync(temp_sync_dir: Path, run: Any) -> None:
    same = {"title": "Same", "cards": []}
    client = _dashboard(temp_sync_dir, [_view("a")])
    directory = temp_sync_dir / "dashboards" / "welcome"
    _write(directory / "01_same.yaml", {"position": 2, **same})
    _write(directory / "02_same_2.yaml", {"position": 3, **same})

    result = run(client, "sync", "dashboards/", "--yes")

    assert result.exit_code == 1, result.output
    assert "Everything is in sync" not in result.output


# --- review round 4: after #12 ------------------------------------------------


@pytest.mark.parametrize("filtered", [True, False])
def test_id_changed_committed_never_pushed_is_a_rename(
    temp_sync_dir: Path, run: Any, filtered: bool
) -> None:
    """HEAD no longer has the old id; only the record of the last push does.
    A filtered read must still read it from HA (previous_ids)."""
    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    path = temp_sync_dir / "automations" / "a.yaml"
    _edit(path, description="v1")
    assert run(client, "push", "automations/", "--yes").exit_code == 0
    _edit(path, id="a2")
    _commit(temp_sync_dir)

    target = "automations/a.yaml" if filtered else "automations/"
    result = run(client, "push", target, "--yes")

    assert result.exit_code == 0, result.output
    assert "rename automations/a.yaml (a -> a2)" in result.output
    assert list(remote) == ["a2"]


def test_push_all_sync_deletions_one_file(temp_sync_dir: Path, run: Any) -> None:
    """--all with --sync-deletions and nothing to delete needs no HA list."""
    helpers = {"d1": {"id": "sensor.d1", "name": "D1", "source": "sensor.x", "round": 2}}
    _write(
        temp_sync_dir / "helpers" / "derivative" / "d1.yaml", {"entry_id": "d1", **helpers["d1"]}
    )
    _commit(temp_sync_dir)
    client = _config_entry_client("derivative", helpers)

    result = run(client, "push", "helpers/derivative/d1.yaml", "--all", "--sync-deletions", "--yes")

    assert result.exit_code == 0, result.output
    assert _saved(client.update_config_entry) == ["d1"]


def test_push_all_sync_deletions_one_template(temp_sync_dir: Path, run: Any) -> None:
    helpers = {"e1": {"id": "sensor.e1", "name": "E1", "state": "{{ 1 }}"}}
    _write(
        temp_sync_dir / "helpers" / "template" / "sensor" / "e1.yaml",
        {"entry_id": "e1", **helpers["e1"]},
    )
    _commit(temp_sync_dir)
    client = _config_entry_client("template", helpers)
    client.set(
        "get_template_helpers",
        side_effect=lambda *_a: [
            {"entry_id": e, "name": h["name"], "state": h["state"], "step_id": "sensor"}
            for e, h in helpers.items()
        ],
    )

    result = run(
        client,
        "push",
        "helpers/template/sensor/e1.yaml",
        "--all",
        "--sync-deletions",
        "--yes",
    )

    assert result.exit_code == 0, result.output
    assert _saved(client.update_template_helper) == ["e1"]


def test_rewritten_commit_is_held_with_a_fitting_message(temp_sync_dir: Path, run: Any) -> None:
    """Amending the pushed commit: the file matches the (new) committed version,
    and ha-sync can't tell that from a revert. It says so."""
    remote = {"a": _auto("a")}
    client = _automations(temp_sync_dir, remote, "a")
    path = temp_sync_dir / "automations" / "a.yaml"
    _edit(path, description="v1")
    _commit(temp_sync_dir)
    # Committed before the first push, with nothing recorded yet: --ours.
    assert run(client, "push", "automations/", "--yes", "--ours").exit_code == 0
    _edit(path, description="v2")
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qa", "--amend", "-m", "x"],
        cwd=temp_sync_dir,
        check=True,
    )

    result = run(client, "push", "automations/", "--yes")

    assert result.exit_code == 3, result.output
    assert "rewritten commit" in result.output
    assert remote["a"]["description"] == "v1"


# --- the record file itself ----------------------------------------------------


def _syncer() -> Any:
    from ha_sync.sync.automations import AutomationSyncer

    return AutomationSyncer(FakeHA(), SyncConfig(HA_URL="x", HA_TOKEN="t"))  # type: ignore[arg-type,call-arg]


def test_concurrent_saves_keep_both_records(tmp_path: Path) -> None:
    from ha_sync.state import SyncState

    path = tmp_path / "state.json"
    one, two = SyncState(path, "http://ha"), SyncState(path, "http://ha")
    one.record(_syncer(), "a", {"id": "a"})
    two.record(_syncer(), "b", {"id": "b"})
    one.save()
    two.save()

    assert set(SyncState(path, "http://ha").recorded(_syncer())) == {"a", "b"}
    assert not list(tmp_path.glob("*.tmp")) and not list(tmp_path.glob(".state-*"))


def test_other_instances_records_are_kept(tmp_path: Path) -> None:
    from ha_sync.state import SyncState

    path = tmp_path / "state.json"
    other = SyncState(path, "http://other")
    other.record(_syncer(), "x", {"id": "x"})
    other.save()
    this = SyncState(path, "http://ha")
    this.record(_syncer(), "a", {"id": "a"})
    this.save()

    assert set(SyncState(path, "http://other").recorded(_syncer())) == {"x"}
    assert set(SyncState(path, "http://ha").recorded(_syncer())) == {"a"}


def test_unreadable_record_is_no_records(tmp_path: Path, capsys: Any) -> None:
    from ha_sync.state import SyncState

    path = tmp_path / "state.json"
    path.write_text("{not json")

    state = SyncState(path, "http://ha")

    assert state.recorded(_syncer()) == {}
    assert "ignoring" in capsys.readouterr().err
    state.record(_syncer(), "a", {"id": "a"})
    state.save()
    assert set(SyncState(path, "http://ha").recorded(_syncer())) == {"a"}


# --- the filter itself ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("file_path", "file_filter", "matches"),
    [
        ("automations/foo.yaml", "automations", True),
        ("automations/foo.yaml", "automations/foo.yaml", True),
        ("automations/foo.yaml", "automations/foo", True),
        ("helpers/input_text/next_flight_time.yaml", "helpers/input_text/next_flight", False),
        ("helpers/input_text/next_flight_time.yaml", "helpers/input_text/next_flight.yaml", False),
        ("automations_old/foo.yaml", "automations", False),
        ("dashboards/welcome", "dashboards/welcome/00_oasis.yaml", True),
        ("dashboards/welcome_2", "dashboards/welcome/00_oasis.yaml", False),
        ("dashboards/welcome/01_b.yaml", "dashboards/welcome/00_a.yaml", False),
    ],
)
def test_matches_filter_by_path_components(file_path: str, file_filter: str, matches: bool) -> None:
    assert _matches_filter(file_path, Path(file_filter)) is matches
